"""
context_compactor.py

Auto-compacts conversation history when approaching context window limits.
Summarizes older messages via the same LLM, preserving key context.
"""

import asyncio
import hashlib
import json
import copy
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any, Dict, List, Optional

from src.model_context import estimate_text_tokens, get_context_length, estimate_tokens
from src.llm_core import llm_call_async
from src.endpoint_resolver import resolve_endpoint
from src.utility_effort import effort_for_call
from src.settings import get_setting
from core.models import ChatMessage

logger = logging.getLogger(__name__)


class ContextCompactionBlocked(ValueError):
    """A deterministic projection cannot be submitted safely."""


def _content_as_text(content: Any) -> str:
    """Flatten a message's content to plain text.

    Handles the three shapes that flow through history: a plain string, a
    multimodal list of content blocks (vision/image attachments), and None
    (assistant turns that carried only native tool_calls persist content as
    None). Returns "" for anything without text so callers can safely slice
    the result.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("text")
        )
    return ""


_MULTIMODAL_IMAGE_TYPES = {"image_url", "input_image", "image"}


def _has_preservable_content(content: Any) -> bool:
    """Retain nonblank text or nonempty multimodal blocks after tool-call removal."""
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return bool(content)
    return False


def prune_multimodal_images(
    messages: List[Dict],
    *,
    max_images: int = 8,
) -> List[Dict]:
    """Keep uniformly sampled visual blocks across a multimodal history."""

    image_locations = []
    for message_index, message in enumerate(messages):
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for content_index, item in enumerate(content):
            if isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES:
                image_locations.append((message_index, content_index))

    limit = max(0, int(max_images))
    if len(image_locations) <= limit:
        return list(messages)
    if limit == 0:
        selected = set()
    elif limit == 1:
        selected = {image_locations[-1]}
    else:
        last = len(image_locations) - 1
        selected = {
            image_locations[round(index * last / (limit - 1))]
            for index in range(limit)
        }

    pruned = []
    for message_index, message in enumerate(messages):
        if not isinstance(message, dict):
            pruned.append(message)
            continue
        cloned = dict(message)
        content = message.get("content")
        if isinstance(content, list):
            cloned["content"] = [
                item for content_index, item in enumerate(content)
                if not (
                    isinstance(item, dict)
                    and item.get("type") in _MULTIMODAL_IMAGE_TYPES
                    and (message_index, content_index) not in selected
                )
            ]
        pruned.append(cloned)
    return pruned


_IMAGE_TURN_LABEL_RE = re.compile(r"\[Image(?:s)?(?:[ \t]{1,64}attached)?:[ \t]{0,64}([^\]]{1,512})\]", re.IGNORECASE)


def _image_turn_label(message: Dict) -> str:
    """Best-effort '[Image: name]' label for a message whose image parts are dropped."""
    name = ""
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES:
                image_url = item.get("image_url")
                candidate = item.get("name") or (image_url.get("name") if isinstance(image_url, dict) else None)
                if candidate:
                    name = str(candidate)
                    break
        if not name:
            text = _content_as_text(content)
            match = _IMAGE_TURN_LABEL_RE.search(text)
            if match:
                name = match.group(1).strip()
    return f"[Image: {name}]" if name else "[Image]"


def keep_recent_image_turns(messages: List[Dict], *, keep: int = 2) -> List[Dict]:
    """Keep image parts only for the last `keep` messages that carry an image.

    Older image blocks are dropped and replaced with a short ``[Image: name]``
    text label so the model still knows a picture was shared (and its name)
    without paying the image tokens on every later turn. Non-text, non-image
    multimodal blocks (e.g. audio) are left untouched.
    """
    limit = max(0, int(keep))
    image_messages = [
        index for index, message in enumerate(messages)
        if isinstance(message, dict)
        and isinstance(message.get("content"), list)
        and any(
            isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES
            for item in message["content"]
        )
    ]
    if len(image_messages) <= limit:
        return list(messages)
    selected = set(image_messages[len(image_messages) - limit:]) if limit else set()

    trimmed: List[Dict] = []
    for message_index, message in enumerate(messages):
        if message_index in selected or not isinstance(message, dict):
            trimmed.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list):
            trimmed.append(message)
            continue
        kept_blocks = [
            dict(item) if isinstance(item, dict) else item for item in content
            if not (isinstance(item, dict) and item.get("type") in _MULTIMODAL_IMAGE_TYPES)
        ]
        if len(kept_blocks) == len(content):
            trimmed.append(message)
            continue
        label = _image_turn_label(message)
        # Attach the label to the trailing text block when possible so we do not
        # introduce an extra content block; otherwise append a fresh text block.
        labelled = False
        for item in reversed(kept_blocks):
            if isinstance(item, dict) and item.get("type") == "text":
                item["text"] = (item.get("text") or "").rstrip() + f"\n{label}"
                labelled = True
                break
        if not labelled:
            kept_blocks.append({"type": "text", "text": label})
        cloned = dict(message)
        cloned["content"] = kept_blocks
        trimmed.append(cloned)
    return trimmed


COMPACT_THRESHOLD = 0.85  # Trigger compaction at 85% of context window
SUMMARY_MAX_TOKENS = 1024
# Summaries may take up to one part in this many of the context window.
SUMMARY_CONTEXT_SHARE = 8
_SUMMARY_HEADING = "[Conversation summary"
SMALL_CONTEXT_LIMIT = 8192  # Models with context <= this get aggressive trimming


def auto_compact_threshold_percent() -> int:
    """Configured auto-compaction threshold, clamped to a sane UI range."""
    try:
        value = int(get_setting("auto_compact_threshold_percent", int(COMPACT_THRESHOLD * 100)) or 85)
    except (TypeError, ValueError):
        value = int(COMPACT_THRESHOLD * 100)
    return max(50, min(95, value))

# Cursor-style self-summarization prompt — produces structured, dense summaries
SELF_SUMMARY_SYSTEM_PROMPT = """You are summarizing a conversation with Ajax, the user's AI assistant, to preserve context after compaction. Produce a structured summary that lets Ajax continue seamlessly. Ajax is the assistant's name; Odysseus is the app name.

Use this format:

## Conversation Summary
**Turns summarized:** {count}  |  **Compactions so far:** {n}

### User Goal
One sentence describing what the user is trying to accomplish.

### What Was Done
- Bullet points of completed actions, decisions made, and key outputs
- Include specific file paths, function names, variable names, URLs, and config values
- Note any errors encountered and how they were resolved

### Current State
What is the system/code/task state right now? What was the last thing discussed?

### Pending / Next Steps
- What remains to be done
- Any open questions or blockers

### Key Context
- Important constraints, preferences, or decisions that must not be forgotten
- Specific values: model names, ports, paths, credentials references, versions

Keep the summary under 1000 tokens. Be dense — every token should carry information. Do not include pleasantries or meta-commentary."""


def normalize_compaction_summary(summary: str) -> str:
    """Remove redundant leading title text before adding our wrapper."""
    text = (summary or "").strip()
    text = re.sub(r"^(?:#{1,3}\s*)?Conversation Summary\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\*\*Conversation Summary\*\*\s*", "", text, flags=re.IGNORECASE)
    return text.lstrip()


def _adjust_split_point_for_tool_groups(msgs: List[Dict], split_point: int) -> int:
    """Adjust split_point so it does not divide an atomic tool-call group.

    An assistant tool_calls message and its corresponding role: tool results
    form one protocol group. Moving the split point before the group preserves
    the entire group in the recent slice.
    """
    if split_point <= 0 or split_point >= len(msgs):
        return split_point
    i = 0
    while i < len(msgs):
        m = msgs[i]
        if isinstance(m, Mapping) and m.get("role") == "assistant" and m.get("tool_calls"):
            start = i
            j = i + 1
            while j < len(msgs) and isinstance(msgs[j], Mapping) and msgs[j].get("role") == "tool":
                j += 1
            end = j
            if start < split_point < end:
                return start if start > 0 else end
            i = end
        else:
            i += 1
    return split_point


def _split_before_user_message(msgs: List[Dict], split_point: int) -> int:
    """Move split_point to the nearest message that starts an exchange.

    The kept messages must start with a user message: the agent engine and many
    chat templates refuse a conversation that starts with an assistant message
    or a tool result. 0 means that there is nothing to split.
    """
    starts = [
        index for index, msg in enumerate(msgs)
        if index and isinstance(msg, Mapping) and msg.get("role") == "user"
    ]
    # The later one of two equally near messages frees more room.
    return min(starts, key=lambda index: (abs(index - split_point), -index), default=0)


def start_with_user_message(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Put a note before a conversation that starts with an assistant message.

    That happens when the first message was deleted or did not fit any more.
    """
    first = next((i for i, m in enumerate(messages) if m.get("role") != "system"), None)
    if first is None or messages[first].get("role") != "assistant":
        return messages
    note = {"role": "user", "content": "[Earlier messages of this conversation are not shown.]"}
    return [*messages[:first], note, *messages[first:]]


def _is_summary(msg: Mapping[str, Any]) -> bool:
    return msg.get("role") == "system" and _content_as_text(msg.get("content")).startswith(_SUMMARY_HEADING)


def _summaries_to_replace(system_msgs: List[Dict], context_length: int) -> List[Dict]:
    """Earlier summaries that the next one must take in.

    Several detailed summaries are better than one, as long as they leave room
    for the conversation. In a small window they would otherwise fill it, and
    every message would start another summary.
    """
    summaries = [msg for msg in system_msgs if _is_summary(msg)]
    room = context_length // SUMMARY_CONTEXT_SHARE
    if summaries and estimate_tokens(summaries) + SUMMARY_MAX_TOKENS > room:
        return summaries
    return []


def _sanitize_one_tool_call(call: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(call, Mapping):
        return None
    cid = call.get("id")
    if not cid or not isinstance(cid, (str, int)):
        return None
    cid_str = str(cid).strip()
    if not cid_str:
        return None
    fn = call.get("function")
    if not isinstance(fn, Mapping):
        return None
    name = fn.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    args = fn.get("arguments")
    if args is None:
        args_str = "{}"
    elif isinstance(args, str):
        args_str = args
    elif isinstance(args, (dict, list)):
        try:
            args_str = json.dumps(args)
        except Exception:
            args_str = str(args)
    else:
        args_str = str(args)
    return {
        "id": cid_str,
        "type": str(call.get("type") or "function"),
        "function": {
            "name": name.strip(),
            "arguments": args_str,
        },
    }


def _sanitize_tool_messages(msgs: List[Dict]) -> List[Dict]:
    """Normalize tool-call ordering and atomic call/result groups.

    Combines strict provider predecessor ordering (Gemini/OpenAI require a
    ``user`` or ``tool`` predecessor for ``assistant`` ``tool_calls`` turns)
    with atomic tool-group validation (matching ``tool_call_id`` pairs, no
    duplicate/orphan results, no reused call IDs, safe handling of malformed
    entries, and preservation of multimodal content when calls are stripped).
    Iterates to a fixed point so sanitizing the output is a no-op.
    """
    work = [dict(m) for m in msgs if isinstance(m, Mapping)]
    for _ in range(2 * len(work) + 2):
        normalized = _normalize_tool_messages_once(work)
        if normalized == work:
            break
        work = normalized
    return work


def _normalize_tool_messages_once(msgs: List[Dict]) -> List[Dict]:
    """One normalization pass combining predecessor merge and atomic group matching."""
    merged: List[Dict] = []
    for m in msgs:
        cur_text = m.get("content")
        if (
            m.get("role") == "assistant"
            and m.get("tool_calls")
            and (cur_text is None or isinstance(cur_text, str))
        ):
            text_run: List[Dict] = []
            while (
                merged
                and merged[-1].get("role") == "assistant"
                and not merged[-1].get("tool_calls")
                and isinstance(merged[-1].get("content"), str)
            ):
                text_run.append(merged.pop())
            if text_run:
                text_parts = [
                    msg["content"].strip()
                    for msg in reversed(text_run)
                    if msg["content"].strip()
                ]
                if isinstance(cur_text, str) and cur_text.strip():
                    text_parts.append(cur_text.strip())
                merged_msg = dict(m)
                if text_parts:
                    merged_msg["content"] = "\n\n".join(text_parts)
                merged.append(merged_msg)
                continue
        merged.append(m)

    out: List[Dict] = []
    seen_call_ids: set[str] = set()
    i = 0
    while i < len(merged):
        m = merged[i]
        if not isinstance(m, Mapping):
            i += 1
            continue
        role = m.get("role")
        tool_calls = m.get("tool_calls")
        if role == "assistant" and tool_calls and isinstance(tool_calls, list):
            prev_role = out[-1].get("role") if out else None
            if prev_role not in ("user", "tool"):
                stripped_m = {k: v for k, v in m.items() if k != "tool_calls"}
                if _has_preservable_content(stripped_m.get("content")):
                    out.append(stripped_m)
                i += 1
                continue

            valid_calls = []
            call_map = {}
            for c in tool_calls:
                clean_c = _sanitize_one_tool_call(c)
                if clean_c:
                    cid = clean_c["id"]
                    if cid not in seen_call_ids and cid not in call_map:
                        call_map[cid] = clean_c
                        valid_calls.append(clean_c)
            j = i + 1
            tool_msgs = []
            answered_call_ids = set()
            while j < len(merged):
                nxt = merged[j]
                if not isinstance(nxt, Mapping) or nxt.get("role") != "tool":
                    break
                tid = str(nxt.get("tool_call_id") or "").strip()
                if tid and tid in call_map and tid not in answered_call_ids:
                    tool_msgs.append(dict(nxt))
                    answered_call_ids.add(tid)
                j += 1

            matched_calls = [c for c in valid_calls if c["id"] in answered_call_ids]
            if matched_calls and tool_msgs:
                for c in matched_calls:
                    seen_call_ids.add(c["id"])
                updated_m = dict(m)
                updated_m["tool_calls"] = matched_calls
                out.append(updated_m)
                out.extend(tool_msgs)
            else:
                stripped_m = {k: v for k, v in m.items() if k != "tool_calls"}
                if _has_preservable_content(stripped_m.get("content")):
                    out.append(stripped_m)
            i = j
        elif role == "assistant" and tool_calls:
            stripped_m = {k: v for k, v in m.items() if k != "tool_calls"}
            if _has_preservable_content(stripped_m.get("content")):
                out.append(stripped_m)
            i += 1
        elif role == "tool":
            # Orphan tool message with no preceding assistant tool_calls
            i += 1
        elif role != "assistant" and tool_calls:
            # Stray tool_calls on non-assistant message
            stripped_m = {k: v for k, v in m.items() if k != "tool_calls"}
            out.append(stripped_m)
            i += 1
        else:
            out.append(dict(m))
            i += 1
    return out


def _turn_call_ids(m: Mapping[str, Any]) -> set:
    ids = set()
    meta = m.get("metadata")
    if isinstance(meta, Mapping):
        events = meta.get("tool_events")
        if isinstance(events, list):
            for ev in events:
                if isinstance(ev, Mapping):
                    cid = ev.get("id") or (ev.get("native_call") or {}).get("id")
                    if cid:
                        ids.add(str(cid))
        clean = meta.get("clean_v3_turn")
        if isinstance(clean, list):
            for part in clean:
                if isinstance(part, Mapping):
                    for tc in part.get("tool_calls") or []:
                        if isinstance(tc, Mapping) and tc.get("id"):
                            ids.add(str(tc["id"]))
                    if part.get("tool_call_id"):
                        ids.add(str(part["tool_call_id"]))
    return ids


def _is_already_projected_assistant(messages: Sequence[Mapping[str, Any]], idx: int) -> bool:
    m = messages[idx]
    if m.get("_tool_history") is True:
        return True
    if m.get("tool_calls"):
        return True
    turn_ids = _turn_call_ids(m)
    if idx > 0:
        prev = messages[idx - 1]
        if isinstance(prev, Mapping):
            if prev.get("_tool_history") is True:
                if prev.get("role") == "tool" and turn_ids:
                    if str(prev.get("tool_call_id") or "") in turn_ids:
                        return True
                else:
                    return True
            if (prev.get("metadata") or {}).get("source") == "prior tool results":
                return True
            if prev.get("role") == "tool" and turn_ids and str(prev.get("tool_call_id") or "") in turn_ids:
                return True
    if turn_ids:
        for j in range(len(messages)):
            if j == idx:
                continue
            other = messages[j]
            if not isinstance(other, Mapping):
                continue
            for tc in other.get("tool_calls") or []:
                if isinstance(tc, Mapping) and str(tc.get("id")) in turn_ids:
                    return True
            if str(other.get("tool_call_id") or "") in turn_ids:
                return True
    return False


def _estimate_message_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Token estimate for messages, accounting for model-visible tool activity per message."""
    return estimate_tokens(messages) + _tool_activity_tokens(messages)


def _tool_activity_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Tokens that unprojected tool activity adds beyond the messages' own text.

    Unlike estimate_tokens(), this depends on neighbouring messages, so callers
    that drop messages must re-evaluate it on the transcript they keep.
    """
    from src.tool_history import (
        _expand_turn,
        _turn_events,
        OLDER_RESULT_CHARS,
        RECENT_RESULT_CHARS,
        RECENT_TOOL_TURNS,
    )

    unprojected_indices = []
    events_by_index = {}
    for idx, m in enumerate(messages):
        if not isinstance(m, Mapping) or m.get("role") != "assistant":
            continue
        if _is_already_projected_assistant(messages, idx):
            continue
        meta = m.get("metadata")
        if not isinstance(meta, Mapping):
            continue
        events = meta.get("tool_events")
        if isinstance(events, list) and events:
            norm_events = []
            for ev in events:
                if isinstance(ev, Mapping):
                    nev = dict(ev)
                    if not nev.get("tool") and (nev.get("native_call") or {}).get("name"):
                        nev["tool"] = nev["native_call"]["name"]
                    norm_events.append(nev)
            clean_events = _turn_events({"role": "assistant", "metadata": {"tool_events": norm_events}})
            if clean_events:
                events_by_index[idx] = clean_events
                unprojected_indices.append(idx)
        elif isinstance(meta.get("clean_v3_turn"), list):
            unprojected_indices.append(idx)

    if not unprojected_indices:
        return 0

    recent = set(sorted(events_by_index)[-RECENT_TOOL_TURNS:])
    seen_ids: set[str] = set()
    extra_tokens = 0

    for idx in unprojected_indices:
        m = messages[idx]
        if idx in events_by_index:
            limit = RECENT_RESULT_CHARS if idx in recent else OLDER_RESULT_CHARS
            expanded = _expand_turn(events_by_index[idx], limit, seen_ids)
            extra_tokens += estimate_tokens(expanded)
        else:
            clean = m.get("metadata", {}).get("clean_v3_turn") or []
            clean_parts = []
            for part in clean:
                if not isinstance(part, Mapping):
                    continue
                p_role = part.get("role")
                p_calls = part.get("tool_calls")
                p_content = part.get("content")
                if p_role == "assistant" and not p_calls and p_content == m.get("content"):
                    continue
                bounded_part = dict(part)
                if isinstance(p_content, str) and len(p_content) > 1500:
                    bounded_part["content"] = p_content[:1500]
                if isinstance(p_calls, list):
                    bounded_calls = []
                    for tc in p_calls:
                        if not isinstance(tc, Mapping):
                            continue
                        bounded_tc = dict(tc)
                        fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else tc
                        args = str(fn.get("arguments") or "")
                        if len(args) > 1500:
                            new_fn = dict(fn)
                            new_fn["arguments"] = args[:1500]
                            bounded_tc["function"] = new_fn
                        bounded_calls.append(bounded_tc)
                    bounded_part["tool_calls"] = bounded_calls
                clean_parts.append(bounded_part)
            extra_tokens += estimate_tokens(clean_parts)

    return extra_tokens


def _msg_role(msg: Any) -> Optional[str]:
    if isinstance(msg, Mapping):
        return msg.get("role")
    return getattr(msg, "role", None)


def _msg_content(msg: Any) -> Any:
    if isinstance(msg, Mapping):
        return msg.get("content")
    return getattr(msg, "content", None)


def _msg_metadata(msg: Any) -> Dict[str, Any]:
    if isinstance(msg, Mapping):
        meta = msg.get("metadata")
    else:
        meta = getattr(msg, "metadata", None)
    return meta if isinstance(meta, dict) else {}


def _is_direct_user_message(message: Mapping[str, Any]) -> bool:
    # Wrapped tool results and runtime corrections can use the user role.
    if message.get("role") != "user" or message.get("_harness_control"):
        return False
    metadata = _msg_metadata(message)
    return not (metadata.get("trusted") is False and bool(metadata.get("source")))


def _current_request_index(messages: Sequence[Mapping[str, Any]]) -> Optional[int]:
    """Select the latest direct request by provenance, with the synthetic-only fallback."""
    fallback = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        metadata = _msg_metadata(message)
        if message.get("role") != "user" or metadata.get("source") == "slash":
            continue
        if (
            _is_direct_user_message(message)
            and not message.get("_agent_injected")
            and not (metadata.get("trusted") is False and metadata.get("tool_gate_untrusted") is True)
        ):
            return index
        if fallback is None:
            fallback = index
    return fallback


def _record_to_dict(msg: Any) -> Dict[str, Any]:
    if isinstance(msg, Mapping):
        return dict(msg)
    if hasattr(msg, "to_dict") and callable(msg.to_dict):
        return msg.to_dict()
    out: Dict[str, Any] = {"role": _msg_role(msg), "content": _msg_content(msg)}
    meta = _msg_metadata(msg)
    if meta:
        out["metadata"] = dict(meta)
    return out


_INTERNAL_HISTORY_KEYS = (
    "_history_coord",
    "_history_id",
    "_history_sys_count",
    "_history_total",
)


def _history_record_identity(msg: Any) -> tuple:
    meta = _msg_metadata(msg)
    db_id = meta.get("_db_id")
    role = _msg_role(msg)
    content = _msg_content(msg)

    filtered_meta = {
        k: v for k, v in meta.items()
        if k not in _INTERNAL_HISTORY_KEYS
    }

    tool_calls = (
        msg.get("tool_calls")
        if isinstance(msg, Mapping)
        else getattr(msg, "tool_calls", None)
    )
    tool_call_id = (
        msg.get("tool_call_id")
        if isinstance(msg, Mapping)
        else getattr(msg, "tool_call_id", None)
    )

    record_payload = {
        "db_id": str(db_id) if db_id is not None else None,
        "role": str(role) if role is not None else None,
        "content": content,
        "tool_calls": tool_calls,
        "tool_call_id": tool_call_id,
        "metadata": filtered_meta,
    }
    canonical = json.dumps(
        record_payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    fingerprint = hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()
    return (db_id, role, fingerprint)


def _strip_internal_history_keys(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    cleaned: List[Dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, Mapping) and any(k in msg for k in _INTERNAL_HISTORY_KEYS):
            cleaned.append({k: v for k, v in msg.items() if k not in _INTERNAL_HISTORY_KEYS})
        else:
            cleaned.append(msg)
    return cleaned


def _attach_history_coordinates(context_msgs: list, history: list) -> list:
    """Tag context messages with their authoritative index and identity in session.history."""
    if not history or not context_msgs:
        return context_msgs

    real_sys_cnt = 0
    for h_msg in history:
        if _msg_role(h_msg) == "system":
            real_sys_cnt += 1
        else:
            break

    total_len = len(history)
    tagged = [dict(msg) if isinstance(msg, Mapping) else msg for msg in context_msgs]

    if any(isinstance(m, dict) and "_history_coord" in m for m in tagged):
        for m in tagged:
            if not isinstance(m, dict) or "_history_coord" not in m:
                continue
            coord = m.get("_history_coord")
            if isinstance(coord, int) and 0 <= coord < total_len:
                m.setdefault("_history_id", _history_record_identity(history[coord]))
                m.setdefault("_history_sys_count", real_sys_cnt)
                m.setdefault("_history_total", total_len)
        return tagged

    search_start = 0
    for h_idx, h_msg in enumerate(history):
        h_meta = _msg_metadata(h_msg)
        if h_meta.get("source") == "slash":
            continue
        h_role = _msg_role(h_msg)
        h_content = _msg_content(h_msg)
        h_db_id = h_meta.get("_db_id")

        for m_idx in range(search_start, len(tagged)):
            m = tagged[m_idx]
            if not isinstance(m, dict) or "_history_coord" in m:
                continue
            if m.get("_tool_history") is True or m.get("_agent_injected") or m.get("_agent_base_message"):
                continue
            if m.get("role") == "tool" and h_role != "tool":
                continue
            if m.get("role") == "assistant" and m.get("tool_calls") and not h_meta.get("tool_calls"):
                continue
            m_meta = _msg_metadata(m)
            if (
                m.get("role") == "user"
                and m_meta.get("trusted") is False
                and m_meta.get("source")
                and m_meta.get("source") != h_meta.get("source")
            ):
                continue
            m_db_id = m_meta.get("_db_id")
            if h_db_id is not None and m_db_id is not None and h_db_id != m_db_id:
                continue
            if h_role == m.get("role") and (
                h_content == m.get("content") or bool(m.get("reasoning_content"))
            ):
                m["_history_coord"] = h_idx
                m["_history_id"] = _history_record_identity(h_msg)
                m["_history_sys_count"] = real_sys_cnt
                m["_history_total"] = total_len
                search_start = m_idx + 1
                break
    return tagged


def _is_projected_companion(msg: Mapping[str, Any]) -> bool:
    if msg.get("_tool_history") is True:
        return True
    meta = _msg_metadata(msg)
    return meta.get("trusted") is False and meta.get("source") in {
        "prior tool results",
        "background tool result",
    }


def _filter_recent_convo_messages(
    convo_msgs: List[Dict[str, Any]],
    real_sys_cnt: int,
    history_split_index: int,
) -> List[Dict[str, Any]]:
    recent: List[Dict[str, Any]] = []
    for idx, msg in enumerate(convo_msgs):
        coord = msg.get("_history_coord")
        if isinstance(coord, int):
            if real_sys_cnt <= coord < history_split_index:
                continue
            recent.append(msg)
            continue
        if _is_projected_companion(msg):
            next_coord = None
            for nxt in convo_msgs[idx + 1:]:
                c = nxt.get("_history_coord")
                if isinstance(c, int):
                    next_coord = c
                    break
            if next_coord is not None and real_sys_cnt <= next_coord < history_split_index:
                continue
        recent.append(msg)
    return recent


def _format_convo_turn_for_summary(msg: Mapping[str, Any]) -> str:
    """Format one conversation turn for summary input, including tool activity."""
    role = str(msg.get("role", "user")).upper()
    content = _content_as_text(msg.get("content"))

    # Native assistant tool_calls
    calls = msg.get("tool_calls")
    if calls and isinstance(calls, list):
        call_strs = []
        for c in calls:
            if not isinstance(c, Mapping):
                continue
            fn = c.get("function") if isinstance(c.get("function"), Mapping) else c
            name = str(fn.get("name", "tool"))
            args = str(fn.get("arguments", ""))[:200]
            call_strs.append(f"{name}({args})")
        calls_summary = "; ".join(call_strs)
        if content:
            return f"{role}: {content[:1000]}\n  [Tool calls: {calls_summary}]"
        return f"{role} [Tool calls]: {calls_summary}"

    # Native tool result message
    if role == "TOOL":
        call_id = str(msg.get("tool_call_id") or "")
        return f"TOOL RESULT ({call_id}): {content[:1000]}"

    # Stored assistant metadata (tool_events or clean_v3_turn)
    meta = msg.get("metadata") or {}
    if role == "ASSISTANT" and isinstance(meta, Mapping):
        events = meta.get("tool_events")
        if isinstance(events, list) and events:
            event_strs = []
            for ev in events:
                if not isinstance(ev, Mapping) or ev.get("ask_user") or ev.get("context_only"):
                    continue
                nc = ev.get("native_call") if isinstance(ev.get("native_call"), Mapping) else {}
                nr = ev.get("native_result") if isinstance(ev.get("native_result"), Mapping) else {}
                t_name = str(ev.get("tool") or nc.get("name") or "")
                raw_args = ev.get("command") or nc.get("arguments") or ev.get("arguments") or ""
                if isinstance(raw_args, Mapping):
                    raw_args = json.dumps(raw_args, sort_keys=True)
                cmd = str(raw_args)[:150]
                out = str(ev.get("output") or nr.get("content") or "")[:300]
                event_strs.append(f"[{t_name}({cmd}) -> {out}]")
            if event_strs:
                events_summary = "\n  ".join(event_strs)
                if content:
                    return f"{role}: {content[:1000]}\n  {events_summary}"
                return f"{role}:\n  {events_summary}"
        clean = meta.get("clean_v3_turn")
        if isinstance(clean, list) and clean:
            clean_strs = []
            for part in clean:
                if not isinstance(part, Mapping):
                    continue
                p_role = part.get("role")
                p_text = _content_as_text(part.get("content"))[:300]
                if p_role == "tool":
                    clean_strs.append(f"[Tool result: {p_text}]")
                elif isinstance(part.get("tool_calls"), list) and part.get("tool_calls"):
                    c_names = [
                        (c.get("function") if isinstance(c.get("function"), Mapping) else {}).get("name")
                        for c in part["tool_calls"]
                        if isinstance(c, Mapping)
                    ]
                    clean_strs.append(f"[Tool calls: {c_names}]")
            if clean_strs:
                clean_summary = "\n  ".join(clean_strs)
                if content:
                    return f"{role}: {content[:1000]}\n  {clean_summary}"
                return f"{role}:\n  {clean_summary}"

    return f"{role}: {content[:2000]}"


def _message_text_token_estimate(text: str) -> int:
    if not isinstance(text, str):
        return 4
    return estimate_text_tokens(text) + 4


def _truncate_text_to_token_budget(text: str, token_budget: int) -> str:
    """Trim a too-large current user message instead of dropping it entirely."""
    if token_budget <= 32:
        return "[Current user message omitted: it exceeded the model context window.]"

    if not isinstance(text, str):
        # This helper is typed/used as text downstream, so return an empty
        # string rather than the raw non-string (which would move the crash
        # into the caller that concatenates/measures the result).
        return ""
    if estimate_text_tokens(text) <= token_budget - 16:
        return text

    notice = (
        "\n\n[Notice: the pasted message was too large for this model's context "
        "window, so Odysseus kept the beginning and end.]"
    )
    # Binary replacement characters and dense scripts can approach one token
    # per character, while ASCII prose is closer to the historical 0.3 ratio.
    # Find the largest head/tail sample that fits the shared estimator instead
    # of guessing a character count from one language family.
    target = max(64, token_budget - estimate_text_tokens(notice) - 16)
    low, high = 1, len(text)
    best = 1
    while low <= high:
        keep_chars = (low + high) // 2
        head_len = max(1, int(keep_chars * 0.7))
        tail_len = max(0, keep_chars - head_len)
        sample = text[:head_len]
        if tail_len:
            sample += text[-tail_len:]
        if estimate_text_tokens(sample) <= target:
            best = keep_chars
            low = keep_chars + 1
        else:
            high = keep_chars - 1
    head_len = max(1, int(best * 0.7))
    tail_len = max(0, best - head_len)
    tail = text[-tail_len:].lstrip() if tail_len else ""
    return text[:head_len].rstrip() + notice + ("\n\n" + tail if tail else "")


def _truncate_tool_call_args(msg: Dict[str, Any], token_budget: int) -> Dict[str, Any]:
    """Shrink oversized assistant ``tool_calls`` arguments to fit ``token_budget``.

    A tool-only turn persists ``content=None`` with its whole payload in
    ``tool_calls[].function.arguments`` (e.g. a large create_document body), which
    the text-content truncation can't reach — so the message could stay over
    budget and the upstream call would 400. Replace each argument string that
    overflows its share of the budget with a small valid-JSON placeholder,
    preserving ``id``/``type``/``function.name`` so tool/result pairing and
    provider validation are unaffected. Returns msg unchanged when there is
    nothing oversized.
    """
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list) or not tool_calls:
        return msg
    # Budget left after whatever content survived (estimate_tokens counts tool
    # arguments too, so measure content alone here).
    content_tokens = estimate_tokens([{"role": msg.get("role", "assistant"), "content": msg.get("content")}])
    per_call = max(16, (max(0, token_budget - content_tokens)) // len(tool_calls))
    new_calls = []
    changed = False
    for tc in tool_calls:
        fn = tc.get("function") if isinstance(tc, dict) else None
        args = fn.get("arguments") if isinstance(fn, dict) else None
        if isinstance(args, str) and estimate_text_tokens(args) > per_call:
            new_fn = dict(fn)
            new_fn["arguments"] = json.dumps({"_truncated_for_context": len(args)})
            new_tc = dict(tc)
            new_tc["function"] = new_fn
            new_calls.append(new_tc)
            changed = True
        else:
            new_calls.append(tc)
    if not changed:
        return msg
    out = dict(msg)
    out["tool_calls"] = new_calls
    return out


def _truncate_message_to_token_budget(msg: Dict[str, Any], token_budget: int) -> Dict[str, Any]:
    """Return a copy of msg whose text content (and tool-call args) fit token_budget."""
    out = dict(msg)
    content = out.get("content", "")
    if isinstance(content, str):
        out["content"] = _truncate_text_to_token_budget(content, token_budget)
    elif isinstance(content, list):
        remaining = token_budget
        new_content = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                new_content.append(item)
                continue
            text = item.get("text", "")
            truncated = _truncate_text_to_token_budget(text, remaining)
            cloned = dict(item)
            cloned["text"] = truncated
            new_content.append(cloned)
            remaining -= _message_text_token_estimate(truncated)
        out["content"] = new_content
    # A tool-only turn (content=None) carries its payload in tool_calls args,
    # which the branches above can't shrink — handle it so the message can fit.
    return _truncate_tool_call_args(out, token_budget)


def trim_for_context(messages: List[Dict], context_length: int, reserve_tokens: int = 512) -> List[Dict]:
    """Trim system messages to fit within context_length.

    For small-context models, progressively strips:
    1. RAG/memory system messages (keep preset system prompt)
    2. Older conversation turns
    Reserves space for the response.
    """
    budget = context_length - reserve_tokens
    # Text tokens are additive over messages, so count each message once and
    # sum the counts below. Re-tokenizing the transcript for every dropped
    # message made trimming quadratic in conversation length.
    text_tokens = {}
    for msg in messages:
        if id(msg) not in text_tokens:
            text_tokens[id(msg)] = estimate_tokens([msg])

    def _text_tokens(msgs) -> int:
        return sum(text_tokens[id(m)] if id(m) in text_tokens else estimate_tokens([m]) for m in msgs)

    used = _text_tokens(messages) + _tool_activity_tokens(messages)
    if used <= budget:
        return messages

    logger.info(f"Trimming messages: {used} tokens > {budget} budget (ctx={context_length})")

    # Separate system messages from conversation.
    # Messages marked _protected (e.g. active document) are never trimmed.
    system_msgs = []
    protected_msgs = []
    convo_msgs = []
    for msg in messages:
        if msg.get("_protected"):
            protected_msgs.append(msg)
        elif msg.get("role") == "system":
            system_msgs.append(msg)
        else:
            convo_msgs.append(msg)

    # Protected messages count toward budget but are never dropped
    protected_tokens = _text_tokens(protected_msgs)
    budget -= protected_tokens

    # Priority: keep first system msg (preset prompt), drop others (memory, RAG, memo).
    # Exception: a research-spinoff primer (the seeded report that grounds a
    # "Discuss" chat) must never be dropped — it is the conversation's whole
    # knowledge base. Treat any system message carrying research_spinoff_from
    # metadata as essential alongside the leading system prompt.
    def _is_research_primer(m):
        return bool((m.get("metadata") or {}).get("research_spinoff_from"))

    def _is_compaction_summary(m):
        content = m.get("content")
        return isinstance(content, str) and content.lstrip().startswith(
            ("[Conversation summary", "Conversation Summary")
        )

    _primers = [m for m in system_msgs if _is_research_primer(m)]
    _summaries = [m for m in system_msgs if _is_compaction_summary(m)]
    _non_essential = [
        m for m in system_msgs
        if not _is_research_primer(m) and not _is_compaction_summary(m)
    ]
    # The base prompt and the conversation summary are the minimum state
    # needed to continue a task. Summaries used to be classified as ordinary
    # extra system context, so a large route prompt could trim them away right
    # after compaction and send the model the same lost-context request again.
    essential_system = (
        (_non_essential[:1] if _non_essential else [])
        + _primers
        + _summaries
    )
    extra_system = _non_essential[1:]

    essential_tokens = _text_tokens(essential_system)
    convo_token_list = [text_tokens[id(m)] for m in convo_msgs]
    convo_tokens = sum(convo_token_list)
    # System messages carry no tool activity, so this stays valid while the
    # extra and truncated system messages below change.
    convo_activity = _tool_activity_tokens(essential_system + convo_msgs)

    # Try dropping extra system messages one by one (from the end)
    if essential_tokens + convo_tokens + convo_activity <= budget:
        # Dropping extras was enough — try adding back some
        result = list(essential_system)
        running_tokens = essential_tokens + convo_tokens + convo_activity
        for msg in extra_system:
            msg_tokens = _text_tokens([msg])
            if running_tokens + msg_tokens <= budget:
                result.append(msg)
                running_tokens += msg_tokens
            else:
                break
        return _sanitize_tool_messages(result + protected_msgs + convo_msgs)

    # Still too big — truncate the first system message (but keep more than 500 chars)
    if essential_system:
        sys_text = essential_system[0].get("content", "")
        if len(sys_text) > 2000:
            truncated_system = dict(essential_system[0])
            truncated_system["content"] = sys_text[:2000] + "\n[System prompt truncated for context limits]"
            essential_tokens = essential_tokens - estimate_tokens([essential_system[0]]) + estimate_tokens([truncated_system])
            essential_system[0] = truncated_system
            if essential_tokens + convo_tokens + convo_activity <= budget:
                return _sanitize_tool_messages(essential_system + protected_msgs + convo_msgs)

    # Still too big — drop older conversation turns BUT always keep the latest
    # user turn. After a tool round the final message is usually an assistant
    # tool-call or a tool result, not the user's request; treating the last
    # message as "current" drops the real question and lets the model answer
    # stale context on the follow-up round.
    latest_user_idx = -1
    for idx in range(len(convo_msgs) - 1, -1, -1):
        if _is_direct_user_message(convo_msgs[idx]):
            latest_user_idx = idx
            break
    if latest_user_idx < 0:
        # Preserve the historical fallback for callers that only supply
        # synthetic context and no direct user turn.
        for idx in range(len(convo_msgs) - 1, -1, -1):
            if convo_msgs[idx].get("role") == "user":
                latest_user_idx = idx
                break
    if latest_user_idx >= 0:
        current_tail = convo_msgs[latest_user_idx:]
        current_tail_tokens = convo_token_list[latest_user_idx:]
        prior_convo = convo_msgs[:latest_user_idx]
        prior_convo_tokens = convo_token_list[:latest_user_idx]
    else:
        current_tail = convo_msgs[-1:] if convo_msgs else []
        current_tail_tokens = convo_token_list[-1:] if convo_token_list else []
        prior_convo = convo_msgs[:-1] if convo_msgs else []
        prior_convo_tokens = convo_token_list[:-1] if convo_token_list else []

    # Drop complete prior turns, including each answer and tool exchange.
    # An assistant response left at the front of a trimmed transcript loses
    # its request and can mislead the provider about the active turn.
    # Search the turn boundaries for the fewest dropped turns that fit, using
    # the precomputed text counts. This keeps trimming near linear while the
    # context-dependent tool activity is re-evaluated only per probe.
    cuts = [0] + [
        index for index in range(1, len(prior_convo)) if _is_direct_user_message(prior_convo[index])
    ] + [len(prior_convo)]
    kept_text = [0] * (len(prior_convo) + 1)
    for index in range(len(prior_convo) - 1, -1, -1):
        kept_text[index] = kept_text[index + 1] + prior_convo_tokens[index]
    tail_text = sum(current_tail_tokens)

    def _fits_after_cut(cut: int) -> bool:
        activity = _tool_activity_tokens(essential_system + prior_convo[cut:] + current_tail)
        return essential_tokens + kept_text[cut] + tail_text + activity <= budget

    # The last cut drops every prior turn and is accepted unconditionally, as
    # an emptied prior history ends the drop loop. Every other accepted cut fits.
    low, high = 0, len(cuts) - 1
    while low < high:
        middle = (low + high) // 2
        if _fits_after_cut(cuts[middle]):
            high = middle
        else:
            low = middle + 1
    convo_msgs = prior_convo[cuts[low]:] + current_tail

    # If the current request + tool tail is still too large, shrink that tail
    # instead of dropping the latest user turn. Native tool responses can be
    # huge (web search/fetch), and preserving a truncated source block is better
    # than sending the model a prompt with no active user request.
    if current_tail and estimate_tokens(essential_system + protected_msgs + convo_msgs) > budget:
        tail_start = len(convo_msgs) - len(current_tail)
        prefix = essential_system + protected_msgs + convo_msgs[:tail_start]
        available_for_tail = max(64 * len(current_tail), budget - estimate_tokens(prefix))
        per_tail_msg = max(64, available_for_tail // max(1, len(current_tail)))
        convo_msgs[tail_start:] = [
            _truncate_message_to_token_budget(msg, per_tail_msg)
            for msg in current_tail
        ]

    # Last ditch: if the tool tail still cannot fit, keep only the latest user
    # message (truncated if needed). Losing source output is bad; losing the user
    # request is worse and caused visibly crossed answers.
    if current_tail and estimate_tokens(essential_system + protected_msgs + convo_msgs) > budget:
        latest_user = next(
            (m for m in current_tail if _is_direct_user_message(m)),
            next((m for m in current_tail if m.get("role") == "user"), current_tail[0]),
        )
        prefix = essential_system + protected_msgs
        available_for_current = max(64, budget - estimate_tokens(prefix))
        convo_msgs = [_truncate_message_to_token_budget(latest_user, available_for_current)]

    result = _sanitize_tool_messages(essential_system + protected_msgs + convo_msgs)
    logger.info(f"Trimmed to {estimate_tokens(result)} tokens ({len(result)} messages)")
    return result


def _summary_is_untrusted(messages) -> bool:
    """Derive only positive provenance from the observations being summarized."""
    from src.background_tool_jobs import background_result_context
    from src.tool_capabilities import messages_contain_external_untrusted_context
    from src.tool_history import project_tool_history

    if messages_contain_external_untrusted_context(project_tool_history(messages)):
        return True
    for message in messages:
        metadata = message.get("metadata") or {}
        trace = metadata.get("clean_v3_turn")
        if isinstance(trace, list):
            if messages_contain_external_untrusted_context(trace):
                return True
            for part in trace:
                if not isinstance(part, dict):
                    continue
                carried = (part.get("metadata") or {}).get("replayed_gate_sources")
                if part.get("role") == "tool" or (
                    part.get("role") == "assistant" and isinstance(carried, list)
                    and any(isinstance(source, str) and source.strip() for source in carried)
                ):
                    return True
        if background_result_context(metadata) or metadata.get("replayed_gate_sources"):
            return True
    return False


def _summary_gate_metadata(untrusted: bool) -> dict:
    # Build these fields from scratch. No approval state or caller authority
    # travels with the summary, and removing the summary removes its marker.
    return {"trusted": False, "source": "compacted tool context", "tool_gate_untrusted": True} if untrusted else {}


def _required_compaction_indices(
    records: List[Dict[str, Any]], retained_from: Optional[int] = None,
) -> set[int]:
    from src.context_projection import _protected_source_indices, partition_exchanges

    required = _protected_source_indices(records)
    latest_user = _current_request_index(records)
    if latest_user is not None:
        required.add(latest_user)
    if retained_from is not None:
        required.update(range(retained_from, len(records)))
        for _, indices in partition_exchanges(records):
            if required.intersection(indices):
                required.update(indices)
    return required


def _matches_compaction_snapshot(session, snapshot, split, *, allow_append: bool) -> bool:
    from src.context_projection import compute_source_digest

    session_id = getattr(session, "id", None)
    owner = getattr(session, "owner", None)
    history = getattr(session, "history", None)
    length = snapshot.get("length") if isinstance(snapshot, dict) else None
    if (
        not isinstance(history, list) or type(length) is not int or not 0 < length <= len(history)
        or (not allow_append and length != len(history))
        or session_id != snapshot.get("session_id") or owner != snapshot.get("owner")
        or type(split) is not int or not 0 < split < length or split != snapshot.get("split")
    ):
        return False
    try:
        digest = compute_source_digest(history[:length], session_id=session_id, owner=owner)
    except (TypeError, ValueError):
        return False
    return digest == snapshot.get("digest")


async def maybe_compact(
    session,
    endpoint_url: str,
    model: str,
    messages: List[Dict],
    headers: Optional[Dict] = None,
    owner: Optional[str] = None,
    *,
    persist: bool = True,
    compaction_state: Optional[Dict[str, Any]] = None,
    deterministic: bool = False,
    context_length: Optional[int] = None,
    nondestructive: bool = False,
) -> tuple:
    """Check context usage and compact if above threshold.

    ``context_length`` lets a caller that already resolved the turn's window
    supply it, so this helper does not query the endpoint a second time.

    Returns (messages, context_length, was_compacted). Deterministic
    nondestructive compaction raises ContextCompactionBlocked when required
    context cannot be projected safely.
    """
    if context_length is None:
        context_length = await asyncio.to_thread(get_context_length, endpoint_url, model)
    used = _estimate_message_tokens(messages)
    pct = (used / context_length) * 100 if context_length else 0
    threshold = auto_compact_threshold_percent()

    preserve_raw = bool(getattr(session, "preserve_raw_history", False))
    safe_mode = nondestructive or preserve_raw
    reserve_tokens = max(512, int((context_length or 0) * 0.25)) if deterministic else 0
    # A small window can exceed its reserved input budget before the summary
    # trigger. In deterministic safe mode, that input still needs projection.
    over_input_budget = (
        deterministic and safe_mode and context_length > 0
        and used > max(0, context_length - reserve_tokens)
    )
    if pct < threshold and not over_input_budget:
        return messages, context_length, False

    logger.info(
        f"Context at {pct:.1f}% ({used}/{context_length} tokens, threshold={threshold}%) — compacting"
    )

    if deterministic:
        # Unattended workers must not compete with policy generation for the
        # same saturated endpoint just to summarize their own transcript. Trim
        # to 75% so the next tool round has useful headroom. This path is not
        # persisted into interactive history and preserves the active request
        # through trim_for_context's protected-tail rules.
        if safe_mode:
            from src.context_projection import ContextProjector

            projected = ContextProjector(context_length, reserve_tokens).project(messages)
            if projected.blocked:
                raise ContextCompactionBlocked("Required context cannot be projected safely")
            return projected.messages, context_length, projected.messages != messages
        compacted = trim_for_context(
            messages,
            context_length,
            reserve_tokens=reserve_tokens,
        )
        changed = compacted != messages
        if changed:
            logger.info(
                "Deterministically compacted: %s -> %s tokens (%s -> %s messages)",
                used,
                estimate_tokens(compacted),
                len(messages),
                len(compacted),
            )
        return compacted, context_length, changed

    has_session_history = (
        session is not None
        and hasattr(session, "history")
        and isinstance(session.history, list)
        and len(session.history) > 0
    )
    if has_session_history:
        working_messages = _attach_history_coordinates(messages, session.history)
    else:
        working_messages = [dict(m) if isinstance(m, Mapping) else m for m in messages]

    has_coord_messages = any(
        isinstance(m, Mapping) and isinstance(m.get("_history_coord"), int)
        for m in working_messages
    )

    # Split into system preface and conversation
    system_msgs = []
    convo_msgs = []
    for msg in working_messages:
        if msg.get("role") == "system":
            system_msgs.append(msg)
        else:
            convo_msgs.append(msg)

    # Safe mode keeps the current request by itself, so it may split a long turn.
    find_split = _adjust_split_point_for_tool_groups if safe_mode else _split_before_user_message

    # Establish one authoritative stored-history selection for both summary input
    # and persisted deletion boundaries whenever stored history is tracked.
    history_split_index: Optional[int] = None
    planned_state: Optional[Dict[str, Any]] = None
    source_snapshot = None

    if has_session_history and safe_mode:
        from src.context_projection import compute_source_digest

        session_id = getattr(session, "id", None)
        session_owner = getattr(session, "owner", None)
        source_snapshot = {
            "session_id": session_id,
            "owner": session_owner,
            "length": len(session.history),
            "digest": compute_source_digest(session.history, session_id=session_id, owner=session_owner),
        }
    if has_session_history:
        real_sys_cnt = 0
        for m in session.history:
            if _msg_role(m) == "system":
                real_sys_cnt += 1
            else:
                break
        convo_in_hist = [
            (idx, m)
            for idx, m in enumerate(session.history[real_sys_cnt:], start=real_sys_cnt)
            if _msg_metadata(m).get("source") != "slash"
        ]
        if len(convo_in_hist) < 4:
            return messages, context_length, False

        hist_convo_dicts = [_record_to_dict(m) for _, m in convo_in_hist]
        half = find_split(
            hist_convo_dicts, len(hist_convo_dicts) // 2
        )
        if half <= 0 or half >= len(convo_in_hist):
            return messages, context_length, False

        history_split_index = convo_in_hist[half][0]
        split_point = half
        older = hist_convo_dicts[:half]
        recent = _filter_recent_convo_messages(
            convo_msgs, real_sys_cnt, history_split_index
        )
        planned_state = {
            "planned_session_id": getattr(session, "id", None),
            "planned_history_len": len(session.history),
            "history_sys_count": real_sys_cnt,
            "planned_coord_ids": {
                idx: _history_record_identity(m)
                for idx, m in enumerate(session.history)
            },
        }
    elif has_coord_messages:
        first_coord_msg = next(
            m
            for m in working_messages
            if isinstance(m, Mapping) and isinstance(m.get("_history_coord"), int)
        )
        real_sys_cnt = int(first_coord_msg.get("_history_sys_count", 0))
        planned_total = first_coord_msg.get("_history_total")
        coord_convo = [
            (m["_history_coord"], m)
            for m in convo_msgs
            if isinstance(m.get("_history_coord"), int)
            and m["_history_coord"] >= real_sys_cnt
        ]
        if len(coord_convo) < 4:
            return messages, context_length, False

        coord_dicts = [m for _, m in coord_convo]
        half = find_split(
            coord_dicts, len(coord_dicts) // 2
        )
        if half <= 0 or half >= len(coord_convo):
            return messages, context_length, False

        history_split_index = coord_convo[half][0]
        split_point = half
        older = coord_dicts[:half]
        recent = _filter_recent_convo_messages(
            convo_msgs, real_sys_cnt, history_split_index
        )
        planned_state = {
            "planned_session_id": None,
            "planned_history_len": (
                planned_total if isinstance(planned_total, int) else None
            ),
            "history_sys_count": real_sys_cnt,
            "planned_coord_ids": {
                m["_history_coord"]: m.get("_history_id") or _history_record_identity(m)
                for m in working_messages
                if isinstance(m, Mapping) and isinstance(m.get("_history_coord"), int)
            },
        }
    else:
        if len(convo_msgs) < 4:
            return messages, context_length, False
        split_point = len(convo_msgs) // 2
        split_point = find_split(convo_msgs, split_point)
        if split_point <= 0:
            return messages, context_length, False
        older = convo_msgs[:split_point]
        recent = convo_msgs[split_point:]

    if safe_mode:
        from src.context_projection import partition_exchanges

        prompt_required = _required_compaction_indices(convo_msgs)
        if has_session_history:
            history_required = _required_compaction_indices(
                [_record_to_dict(m) for m in session.history], history_split_index,
            )
            older = [message for (i, _), message in zip(convo_in_hist, older) if i not in history_required]
        else:
            required_ids = {id(convo_msgs[i]) for i in prompt_required}
            older = [message for message in older if id(message) not in required_ids]
        recent_ids = {id(message) for message in recent}
        retained = prompt_required | {i for i, message in enumerate(convo_msgs) if id(message) in recent_ids}
        for _, indices in partition_exchanges(convo_msgs):
            if retained.intersection(indices):
                retained.update(indices)
        recent = [message for i, message in enumerate(convo_msgs) if i in retained]
        if not older:
            return messages, context_length, False

    if source_snapshot is not None:
        source_snapshot["split"] = history_split_index

    replaced = [] if safe_mode else _summaries_to_replace(system_msgs, context_length)

    # Build the text to summarize
    convo_text = "\n".join([
        *(f"EARLIER SUMMARY: {_content_as_text(msg.get('content'))}" for msg in replaced),
        *(_format_convo_turn_for_summary(msg) for msg in older),
    ])

    # Count prior compactions from existing summary messages
    compaction_count = sum(
        1 for m in system_msgs
        if "[Conversation summary" in m.get("content", "")
    )

    # Use utility model if configured, otherwise fall back to session model
    util_url, util_model, util_headers = resolve_endpoint(
        "utility",
        fallback_url=endpoint_url,
        fallback_model=model,
        fallback_headers=headers,
        owner=owner,
    )
    compact_url = util_url or endpoint_url
    compact_model = util_model or model
    compact_headers = util_headers if util_url else headers

    prompt = SELF_SUMMARY_SYSTEM_PROMPT.replace(
        "{count}", str(len(older))
    ).replace(
        "{n}", str(compaction_count + 1)
    )
    if replaced:
        prompt += (
            "\n\nThe text starts with the summary of what came before. Your summary replaces it, "
            "so carry over everything in it that still matters."
        )
    summary_messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": convo_text},
    ]

    try:
        summary = await llm_call_async(
            compact_url,
            compact_model,
            summary_messages,
            temperature=0.2,
            max_tokens=SUMMARY_MAX_TOKENS,
            headers=compact_headers,
            timeout=30,
            reasoning_effort=effort_for_call(compact_url, compact_model, owner, session),
        )
    except Exception as e:
        logger.error(f"Compaction summary failed: {e}")
        # Degrade gracefully: keep the conversation intact rather than
        # silently dropping the older half. was_compacted=False signals the
        # caller nothing was summarized; trim_for_context handles length.
        return messages, context_length, False
    summary = normalize_compaction_summary(summary)
    if not summary:
        return messages, context_length, False
    if source_snapshot is not None and not _matches_compaction_snapshot(
        session, source_snapshot, history_split_index, allow_append=False,
    ):
        return messages, context_length, False

    summary_untrusted = _summary_is_untrusted([*replaced, *older])
    kept_system_msgs = [msg for msg in system_msgs if msg not in replaced]
    summary_msg = {
        "role": "system",
        "content": f"[Conversation summary — earlier messages were compacted]\n{summary}",
    }

    if summary_untrusted:
        summary_msg["metadata"] = _summary_gate_metadata(True)
    if safe_mode:
        summary_msg.setdefault("metadata", {}).update(
            compacted=True, untrusted_context=True, execution_authority=False,
        )
        compacted = copy.deepcopy(_strip_internal_history_keys(system_msgs + [summary_msg] + recent))
    else:
        compacted = _strip_internal_history_keys(
            _sanitize_tool_messages(kept_system_msgs + [summary_msg] + recent)
        )

    if compaction_state is not None:
        compaction_state.update({
            "split_point": split_point,
            "summary": summary,
            "summary_untrusted": summary_untrusted,
            "system_msg_count": len(system_msgs),
            "history_split_index": history_split_index,
            "replaced_summaries": len(replaced),
            "planned_state": planned_state,
            # The caller's chosen mode is part of the plan itself, whether the
            # plan is applied now (persist) or deferred. A deferred plan that
            # loses it would later default to destructive replace_messages.
            "nondestructive": bool(nondestructive),
            "preserve_raw_history": preserve_raw,
            "applied": False,
        })
        if safe_mode:
            compaction_state["source_snapshot"] = source_snapshot
    if persist:
        updated = _update_session_history(
            session,
            split_point,
            summary,
            system_msg_count=len(system_msgs),
            summary_untrusted=summary_untrusted,
            history_split_index=history_split_index,
            replaced_summaries=len(replaced),
            planned_state=planned_state,
            nondestructive=safe_mode,
            source_snapshot=source_snapshot,
        )
        if updated is False:
            return messages, context_length, False
        if compaction_state is not None:
            compaction_state["applied"] = True

    new_used = estimate_tokens(compacted)
    logger.info(
        f"Compacted: {used} -> {new_used} tokens "
        f"({len(older)} messages summarized, {len(recent)} kept)"
    )

    return compacted, context_length, True


def apply_compaction_state(
    session,
    compaction_state: Optional[Dict[str, Any]],
    nondestructive: bool = False,
) -> bool:
    """Persist a route-specific compaction after that route commits output.

    Candidate prompts may be compacted speculatively while an explicit
    foreground fallback chain is being tried.  Persisting at construction time
    would let an unavailable route rewrite history before another route answers,
    so callers hold this small plan and apply only the winning route's plan.
    """

    state = compaction_state if isinstance(compaction_state, dict) else None
    if not state or state.get("applied"):
        return False
    summary = state.get("summary")
    split_point = state.get("split_point")
    system_msg_count = state.get("system_msg_count", 0)
    history_split_index = state.get("history_split_index")
    if not isinstance(summary, str) or not (isinstance(split_point, int) or isinstance(history_split_index, int)):
        return False
    planned_state = state.get("planned_state")
    nondestructive = bool(
        nondestructive or state.get("nondestructive") or state.get("preserve_raw_history")
        or getattr(session, "preserve_raw_history", False)
    )
    if nondestructive and "source_snapshot" in state and state["source_snapshot"] is None:
        return False
    call_kwargs: Dict[str, Any] = {
        "system_msg_count": system_msg_count if isinstance(system_msg_count, int) else 0,
        "summary_untrusted": state.get("summary_untrusted") is True,
        "history_split_index": history_split_index if isinstance(history_split_index, int) else None,
        "nondestructive": nondestructive,
        "replaced_summaries": state.get("replaced_summaries", 0),
    }
    if isinstance(planned_state, dict):
        call_kwargs["planned_state"] = planned_state
    if "source_snapshot" in state:
        call_kwargs["source_snapshot"] = state["source_snapshot"]
    updated = _update_session_history(
        session,
        split_point if isinstance(split_point, int) else 0,
        summary,
        **call_kwargs,
    )
    if updated is False:
        return False
    state["applied"] = True
    return True


def apply_compaction_state_for_session(
    session_id: Optional[str],
    compaction_state: Optional[Dict[str, Any]],
) -> bool:
    """Resolve an in-memory session and apply a deferred compaction plan."""

    if not session_id:
        return False
    try:
        from core.models import get_session_manager_instance

        manager = get_session_manager_instance()
        session = manager.get_session(session_id) if manager else None
    except Exception:
        session = None
    return apply_compaction_state(session, compaction_state) if session else False


def _update_session_history(
    session,
    split_point: int,
    summary: str,
    system_msg_count: int = 0,
    summary_untrusted: bool = False,
    *,
    history_split_index: Optional[int] = None,
    replaced_summaries: int = 0,
    planned_state: Optional[Dict[str, Any]] = None,
    nondestructive: bool = False,
    source_snapshot: Optional[Dict[str, Any]] = None,
):
    """Update the in-memory session history after compaction.

    Preserves stored session-history coordinates. Transient prompt messages
    (persona, memory preface, RAG, external webpage text, and projected
    tool messages) must never determine which persisted session records
    are deleted or prepended as system messages.
    """
    nondestructive = nondestructive or getattr(session, "preserve_raw_history", False)
    if not session or not hasattr(session, "history") or not isinstance(session.history, list):
        return not nondestructive

    if nondestructive and source_snapshot is not None and not _matches_compaction_snapshot(
        session, source_snapshot, history_split_index, allow_append=True,
    ):
        return False

    # Determine true persisted system prefix from stored records
    real_system_prefix = []
    for m in session.history:
        if _msg_role(m) == "system":
            real_system_prefix.append(m)
        else:
            break
    real_system_count = len(real_system_prefix)

    # Verify planned selection identity if a deferred or coordinated plan was captured
    if isinstance(planned_state, dict) and (not nondestructive or source_snapshot is None):
        planned_session_id = planned_state.get("planned_session_id")
        actual_session_id = getattr(session, "id", None)
        if (
            planned_session_id is not None
            and actual_session_id is not None
            and planned_session_id != actual_session_id
        ):
            return False
        planned_history_len = planned_state.get("planned_history_len")
        if isinstance(planned_history_len, int) and len(session.history) != planned_history_len:
            return False
        planned_sys_count = planned_state.get("history_sys_count")
        if isinstance(planned_sys_count, int) and real_system_count != planned_sys_count:
            return False
        planned_coord_ids = planned_state.get("planned_coord_ids")
        if isinstance(planned_coord_ids, dict):
            for coord, expected_id in planned_coord_ids.items():
                if not isinstance(coord, int) or coord < 0 or coord >= len(session.history):
                    return False
                if _history_record_identity(session.history[coord]) != expected_id:
                    return False

    # Determine effective split point in session.history
    if history_split_index is not None and real_system_count <= history_split_index <= len(session.history):
        effective_split = history_split_index
    else:
        convo_history = session.history[real_system_count:]
        if not convo_history:
            return False
        if 0 < split_point < len(convo_history) and system_msg_count == real_system_count:
            effective_split = real_system_count + split_point
        else:
            effective_split = real_system_count + (len(convo_history) // 2)

    if effective_split > len(session.history) or effective_split <= real_system_count:
        return False

    if nondestructive:
        from src.context_projection import compute_source_digest, extract_message_id, partition_exchanges

        history = session.history
        records = [_record_to_dict(m) for m in history]
        retained = _required_compaction_indices(records, effective_split)
        if source_snapshot is not None:
            retained.update(_required_compaction_indices(records[:source_snapshot["length"]], effective_split))
        retained.update(i for i in range(real_system_count, effective_split)
                        if _msg_metadata(records[i]).get("source") == "slash")
        for _, indices in partition_exchanges(records):
            if retained.intersection(indices):
                retained.update(indices)
        summarized = [i for i in range(real_system_count, effective_split) if i not in retained]
        if not summarized:
            return False
        summary = normalize_compaction_summary(summary)
        summary_msg = ChatMessage(
            role="system",
            content=f"[Conversation summary]\n{summary}",
            metadata={
                "compacted": True,
                "summarized_count": len(summarized),
                "untrusted_context": True,
                "execution_authority": False,
                **_summary_gate_metadata(summary_untrusted or _summary_is_untrusted([records[i] for i in summarized])),
            },
        )
        projected_history = history[:real_system_count] + [summary_msg] + [
            history[i] for i in sorted(retained) if i >= real_system_count
        ]
        projection = {
            "summary_msg": summary_msg,
            "effective_split": effective_split,
            "summarized_range": (real_system_count, effective_split),
            "summarized_source_indices": summarized,
            "summarized_message_ids": [extract_message_id(history[i], i) for i in summarized],
            "source_digest": compute_source_digest(
                history, session_id=getattr(session, "id", None), owner=getattr(session, "owner", None),
            ),
            "projected_history": copy.deepcopy(projected_history),
            "summary": summary,
            "untrusted": True,
            "nondestructive": True,
        }
        if getattr(session, "active_projection", None) != projection:
            session.active_projection = projection
        return True

    # Keep leading system messages only from real persisted system messages
    system_prefix = list(session.history[:real_system_count])
    earlier = [m for m in system_prefix if _is_summary(_record_to_dict(m))]
    if replaced_summaries:
        if len(earlier) != replaced_summaries:
            return False
        system_prefix = [m for m in system_prefix if m not in earlier]
    else:
        earlier = []
    recent_history = session.history[effective_split:]
    excluded_prefix = [
        m for m in session.history[real_system_count:effective_split]
        if _msg_metadata(m).get("source") == "slash"
    ]
    summary = normalize_compaction_summary(summary)
    summary_msg = ChatMessage(
        role="system",
        content=f"[Conversation summary]\n{summary}",
        metadata={
            "compacted": True,
            "summarized_count": effective_split - real_system_count - len(excluded_prefix) + sum(
                _msg_metadata(m).get("summarized_count") or 0 for m in earlier
            ),
            **_summary_gate_metadata(
                summary_untrusted
                or _summary_is_untrusted([
                    item.to_dict() if hasattr(item, "to_dict") else item
                    for item in [*earlier, *session.history[real_system_count:effective_split]]
                    if _msg_metadata(item).get("source") != "slash"
                ])
            ),
        },
    )
    new_history = system_prefix + [summary_msg] + excluded_prefix + recent_history

    try:
        from core.models import get_session_manager_instance

        manager = get_session_manager_instance()
    except Exception:
        manager = None
    if manager and getattr(session, "id", None):
        sessions_map = getattr(manager, "sessions", None)
        is_managed = not isinstance(sessions_map, dict) or session.id in sessions_map
        if is_managed:
            try:
                ok = manager.replace_messages(session.id, new_history)
            except Exception:
                logger.error("Failed to replace persisted history for session %s", session.id, exc_info=True)
                return False
            if not ok:
                return False
            session.history = new_history
            return True
    session.history = new_history
    return True
