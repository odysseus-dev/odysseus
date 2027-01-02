"""How an Ajax chat turn is prepared before its own engine (src/clean_agent_preview.py) runs it.

Other models use the canonical engine in src/agent_runtime.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import AsyncGenerator, Any
from typing import Dict
from typing import List
from typing import Mapping
from typing import Optional
from typing import Set
from urllib.parse import quote
import collections
import hashlib
import json
import logging
import os
import re
import time

from src.agent_runtime.authority import MISSING_AUTHORITY
from src.agent_runtime.runtime_selection import is_compact_preview_contract
from src.agent_tools import FUNCTION_TOOL_SCHEMAS
from src.whatsapp.names import ALL_TOOLS as WHATSAPP_TOOLS
from src.agent_tools import MAX_AGENT_ROUNDS
from src.ajax_model import is_ajax_model
from src.model_profiles import ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE
from src.model_profiles import tool_schema_profile
from src.tool_approvals import ExactToolApproval
from src.tool_policy import ToolPolicy
from src.tool_policy import WEB_TOOL_NAMES
from src.tool_security import delegated_credential_blocked_tools
from src.tool_security import plan_mode_disabled_tools
from src.tool_utils import get_mcp_manager


def workspace_artifact_is_usable(path: Path) -> bool:
    """Reject empty files and obvious text placeholders with binary suffixes."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        suffix = path.suffix.casefold()
        header = path.read_bytes()[:32]
    except OSError:
        return False

    signatures = {
        ".png": (b"\x89PNG\r\n\x1a\n",),
        ".jpg": (b"\xff\xd8\xff",),
        ".jpeg": (b"\xff\xd8\xff",),
        ".gif": (b"GIF87a", b"GIF89a"),
        ".pdf": (b"%PDF-",),
        ".bmp": (b"BM",),
        ".tif": (b"II*\x00", b"MM\x00*"),
        ".tiff": (b"II*\x00", b"MM\x00*"),
        ".webm": (b"\x1aE\xdf\xa3",),
        ".wav": (b"RIFF",),
        ".docx": (b"PK\x03\x04",),
        ".xlsx": (b"PK\x03\x04",),
        ".pptx": (b"PK\x03\x04",),
    }
    if suffix in signatures:
        if not any(header.startswith(signature) for signature in signatures[suffix]):
            return False
        if suffix == ".wav" and header[8:12] != b"WAVE":
            return False
    elif suffix == ".webp":
        if not (header.startswith(b"RIFF") and header[8:12] == b"WEBP"):
            return False
    elif suffix in {".mp4", ".mov", ".m4v"}:
        if len(header) < 12 or header[4:8] != b"ftyp":
            return False
    return True


_MUTATION_COMMAND_RE = re.compile(
    r"(?:\b(?:write_file|edit_file|apply_patch|touch|tee|cp|mv|mkdir|ln|install)\b|"
    r"\b(?:ffmpeg|sox)\b[^\n;&|]*(?:/workspace/|\.(?:mp4|webm|mov|mkv|avi|mp3|wav|m4a|aac|flac|ogg|opus)\b)|"
    r"\bsed\s+-[A-Za-z]*i[A-Za-z]*(?:\.[^\s;&|]+)?\b|\bperl\s+-p?i(?:[A-Za-z]*)?\b|"
    r"(?:^|\s)>{1,2}\s*|"
    r"\.(?:save|savefig|write_text|write_bytes|to_csv|to_json|to_excel|to_parquet|"
    r"to_html|to_markdown|to_pickle|to_feather|mkdir|symlink_to|rename|replace|"
    r"unlink)\s*\(|"
    r"\b(?:os\.(?:makedirs|mkdir|rename|replace|remove|unlink|symlink)|"
    r"shutil\.(?:copy|copy2|copyfile|copytree|move))\s*\(|"
    r"\bopen\s*\([^\n]{0,240}?[\"'](?:w|a|x)[+b]?[\"'])",
    re.IGNORECASE,
)


def _command_text(value: str) -> str:
    text = str(value or "").strip()
    if not text.startswith("{"):
        return text
    try:
        payload = json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return text
    if not isinstance(payload, Mapping):
        return text
    for key in ("command", "cmd", "shell"):
        command = payload.get(key)
        if isinstance(command, str) and command.strip():
            return command.strip()
    return text


def command_has_mutation_effect(command: str) -> bool:
    """Return whether a shell or Python command visibly mutates workspace state."""

    return bool(_MUTATION_COMMAND_RE.search(_command_text(command)))


logger = logging.getLogger(__name__)


_MODEL_TOOL_SURFACES = {"none", "compact", "full", "spec"}


def _normalize_model_tool_surface(value: Any) -> str:
    value = str(value or "").strip().lower()
    return value if value in _MODEL_TOOL_SURFACES else ""


def _parse_model_tool_modes(raw: Any) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    modes: Dict[str, str] = {}
    for key, value in data.items():
        model_id = str(key or "").strip()
        mode = _normalize_model_tool_surface(value)
        if model_id and mode:
            modes[model_id] = mode
    return modes


def _model_id_tokens(value: Any) -> List[str]:
    leaf = os.path.basename(str(value or "").strip().rstrip("/")).lower()
    return [part for part in re.split(r"[^a-z0-9]+", leaf) if part]


def _model_tool_mode_for_model(modes: Dict[str, str], model: str) -> str:
    """Resolve a per-model tool mode across exact ids and runtime aliases."""

    model = str(model or "").strip()
    if not model or not modes:
        return ""
    exact = modes.get(model)
    if exact:
        return exact
    lowered = model.lower()
    for key, mode in modes.items():
        if str(key or "").strip().lower() == lowered:
            return mode

    requested_tokens = _model_id_tokens(model)
    if not requested_tokens:
        return ""
    matches: List[str] = []
    for key, mode in modes.items():
        configured_tokens = _model_id_tokens(key)
        if not configured_tokens:
            continue
        if configured_tokens == requested_tokens:
            matches.append(mode)
        elif (
            len(requested_tokens) >= 2
            and len(configured_tokens) > len(requested_tokens)
            and configured_tokens[: len(requested_tokens)] == requested_tokens
        ):
            matches.append(mode)
    return matches[0] if len(matches) == 1 else ""


def _note_list_summary_from_tool_output(raw: str, max_items: int = 20) -> str:
    """Format manage_notes list/search output for chat without an LLM pass."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    # Clean-v3 can carry an in-process result through a generic executor
    # envelope, leaving the event output as serialized JSON. Unwrap only the
    # known text fields so the canonical note-link renderer still owns the
    # final response.
    for _ in range(3):
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            break
        if not isinstance(payload, dict):
            break
        nested = next((payload.get(key) for key in ("results", "output", "response", "content")
                       if isinstance(payload.get(key), str) and payload.get(key).strip()), None)
        if nested is None:
            break
        raw = nested.strip()
    titles: list[str] = []
    for line in raw.splitlines():
        m_pre = re.match(r"^\s*-\s+\[([^\]]+)\]\s+\*\*", line)
        if not m_pre:
            continue
        rest_line = line[m_pre.end():]
        close_bold = rest_line.find("**")
        if close_bold < 0:
            continue
        note_id = " ".join(m_pre.group(1).split())
        title = " ".join(rest_line[:close_bold].split())
        suffix = " ".join(rest_line[close_bold + 2:].split())
        is_checklist = bool(re.search(r"\[checklist\]", suffix, re.IGNORECASE))
        is_pinned = bool(re.search(r"\[PINNED\]", suffix, re.IGNORECASE))
        suffix = re.sub(r"\[checklist\]", " ", suffix, flags=re.IGNORECASE)
        suffix = re.sub(r"\[PINNED\]", " ", suffix, flags=re.IGNORECASE)
        suffix = " ".join(suffix.split())
        prefix = "☑️" if is_checklist else "📝"
        pinned = " 📌" if is_pinned else ""
        label = f"{prefix} [{title}](#note-{note_id}){pinned} {suffix}".strip()
        if label:
            titles.append(label)
    if not titles:
        if re.search(r"\b(no notes|0 notes|found 0)\b", raw, re.IGNORECASE):
            return "No notes found."
        return ""
    total = len(re.findall(r"^\s*-\s+\[[^\]]+\]\s+\*\*", raw, re.MULTILINE))
    heading_count = total or len(titles)
    lines = [f"Here are your notes ({heading_count}):"]
    shown = titles[:max_items]
    hidden = titles[max_items:]
    lines.extend(shown)
    if hidden:
        hidden_text = "\n".join(hidden)
        hidden_id = hashlib.sha256(hidden_text.encode("utf-8")).hexdigest()[:12]
        lines.append(f"<!-- ody-more-notes:{hidden_id}\n{hidden_text}\n-->\n[...and {len(hidden)} more notes](#notes-more-{hidden_id})")
    return "\n".join(lines)


def _memory_list_summary_from_tool_output(raw: str, max_items: int = 20) -> str:
    """Keep broad memory listings reviewable without dumping the whole store."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    # The memory tool may already return the compact form. Treat it as a
    # complete answer so the agent does not spend a second round asking the
    # model to summarize an answer that is already summarized.
    compact_norm = " ".join(raw.split())
    compact_core = compact_norm[:-1] if compact_norm.endswith(".") else compact_norm
    if compact_core.endswith(")"):
        lparen = compact_core.find(" (")
        if lparen != -1 and ")" not in compact_core[lparen + 2:-1]:
            compact_core = compact_core[:lparen]
    if re.fullmatch(r"^Memory: \d+ saved entries?$", compact_core, re.IGNORECASE):
        return raw.strip()
    if re.search(r"\bno memories found\b", raw, re.IGNORECASE):
        return "No saved memories found."
    count_match = re.search(r"Found\s+(\d+)\s+memory entries", raw, re.IGNORECASE)
    compact_count_match = re.search(r"Memory:\s+(\d+)\s+saved\s+entries?", raw, re.IGNORECASE)
    if not count_match:
        if not compact_count_match:
            return ""
    total = int((count_match or compact_count_match).group(1))
    categories: collections.Counter[str] = collections.Counter()
    items: list[str] = []
    all_items: list[str] = []
    for line in raw.splitlines():
        match = re.match(r"^\s*-\s+\[([^\]]+)\]", line)
        if match:
            categories[match.group(1).strip().lower()] += 1
        item_pre = re.match(r"^\s*-\s+\[([^\]]+)\]\s+`([^`]+)`\s+[—-]\s+", line)
        if item_pre and line[item_pre.end():].strip():
            category = item_pre.group(1).strip()
            memory_id = item_pre.group(2).strip()
            text = " ".join(line[item_pre.end():].split())
            row = f"- [{category} {memory_id}](#memory-{quote(memory_id, safe='')}) — {text}"
            all_items.append(row)
            if len(items) < max_items:
                items.append(row)
    compact_header_match = re.search(
        r"^(Memory:\s+\d+\s+saved\s+entr(?:y|ies)(?:\s+\([^\n]+\))?\.?)",
        raw.strip(),
        re.IGNORECASE,
    )
    if compact_header_match:
        header = compact_header_match.group(1).strip()
    else:
        category_text = ", ".join(
            f"{name} {count}" for name, count in sorted(categories.items())
        )
        suffix = f" ({category_text})" if category_text else ""
        header = f"Memory: {total} saved entr{'y' if total == 1 else 'ies'}{suffix}."
    if not items:
        return header
    remaining = total - len(items)
    if remaining > 0:
        # The Memory panel owns the complete browser. Embedding every omitted
        # memory in an invisible chat payload turned a simple list into a huge
        # terminal SSE event and copied private text into chat history.
        items.append(
            f"...and {remaining} more saved memories. [Open Memory to browse all](#memory)."
        )
    return "\n".join([header, *items])


def _document_list_summary_from_tool_output(raw: str, max_items: int = 8) -> str:
    """Format manage_documents list output for chat without an LLM pass."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw.strip()
    if text.startswith("AI: "):
        text = text[4:].strip()
    if re.search(r"\b(no documents|0 documents|found 0)\b", text, re.IGNORECASE):
        return "No documents found."
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    # manage_documents already returns click-ready markdown rows. Keep its
    # compact shape, but cap very large libraries for chat.
    heading = lines[0]
    rows = [line for line in lines[1:] if line.startswith(("-", "*"))]
    if rows:
        continuation = next(
            (
                row
                for row in rows
                if re.match(r"^[-*]\s+\.\.\.and\s+\d+\s+more\b", row, re.IGNORECASE)
            ),
            "",
        )
        real_rows = [
            row
            for row in rows
            if not re.match(r"^[-*]\s+\.\.\.and\s+\d+\s+more\b", row, re.IGNORECASE)
        ]
        clipped = real_rows[:max_items]
        if continuation:
            clipped.append(continuation)
        elif len(real_rows) > len(clipped):
            clipped.append(f"- ...and {len(real_rows) - len(clipped)} more")
        return "\n".join([heading, *clipped])
    return "\n".join(lines[: max_items + 1])


def _calendar_listing_row(line: str) -> tuple[str, str, str, str] | None:
    """Parse a calendar row while advancing through delimiters only once."""
    cursor = 0
    while cursor < len(line) and line[cursor].isspace():
        cursor += 1
    if cursor >= len(line) or line[cursor] != "-":
        return None
    cursor += 1
    if cursor >= len(line) or not line[cursor].isspace():
        return None
    while cursor < len(line) and line[cursor].isspace():
        cursor += 1
    when_start = cursor
    colon = line.find(":", when_start + 1)
    marker_from = when_start
    while colon >= 0:
        spacing = colon + 1
        if spacing < len(line) and line[spacing].isspace():
            while spacing < len(line) and line[spacing].isspace():
                spacing += 1
            if spacing < len(line) and line[spacing] == "[":
                title_start = spacing + 1
                marker = line.find("](#event-", max(title_start, marker_from))
                while marker >= 0:
                    identifier_start = marker + len("](#event-")
                    close = line.find(")", identifier_start)
                    if close > identifier_start:
                        return (
                            line[when_start:colon],
                            line[title_start:marker],
                            line[identifier_start:close],
                            line[close + 1:],
                        )
                    marker = line.find("](#event-", marker + 1)
                marker_from = len(line)
        colon = line.find(":", colon + 1)
    return None


def _calendar_list_summary_from_tool_output(
    raw: str,
    max_items: int = 20,
    include_details: bool = False,
    user_text: str = "",
) -> str:
    """Format manage_calendar list_events output for chat without an LLM pass."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw[4:].strip() if raw.startswith("AI: ") else raw.strip()
    if re.search(r"\bno events between\b", text, re.IGNORECASE):
        query = str(user_text or "").lower()
        if re.search(r"\btoday(?:'?s)?\b", query):
            return "You have no events today."
        if re.search(r"\btomorrow(?:'?s)?\b", query):
            return "You have no events tomorrow."
        return text.splitlines()[0]

    def format_when(value: str) -> str:
        raw_when = re.sub(r"\s+", " ", value or "").strip()
        # The model reads each time with its weekday. The list shows the date alone.
        raw_when = re.sub(r"\b[A-Z][a-z]+day (?=\d{4}-)", "", raw_when)
        all_day_match = re.match(r"^(\d{4}-\d{2}-\d{2})\s*\(all day\)$", raw_when, re.IGNORECASE)
        if all_day_match:
            try:
                parsed = datetime.fromisoformat(all_day_match.group(1))
                return f"{parsed.strftime('%b')} {parsed.day} · All day"
            except ValueError:
                return raw_when

        parts = [p.strip() for p in raw_when.split("->", 1)]
        if len(parts) != 2:
            return raw_when
        try:
            start = datetime.fromisoformat(parts[0].replace("Z", "+00:00"))
            end = datetime.fromisoformat(parts[1].replace("Z", "+00:00"))
            if start.tzinfo is not None:
                from src.user_time import user_timezone
                start = start.astimezone(user_timezone())
                end = end.astimezone(user_timezone())
        except (TypeError, ValueError):
            return raw_when

        def time_label(dt: datetime) -> str:
            return f"{dt.hour % 12 or 12}:{dt.strftime('%M %p')}"

        start_date = f"{start.strftime('%b')} {start.day}"
        if start.date() == end.date():
            return f"{start_date}, {time_label(start)}–{time_label(end)}"
        end_date = f"{end.strftime('%b')} {end.day}"
        return f"{start_date}, {time_label(start)}–{end_date}, {time_label(end)}"

    items: list[str] = []
    current_item_idx = -1
    for line in text.splitlines():
        parsed_row = _calendar_listing_row(line)
        if parsed_row is None:
            if include_details and current_item_idx >= 0:
                detail = re.sub(r"\s+", " ", line).strip()
                if detail and not detail.startswith("-"):
                    items[current_item_idx] = f"{items[current_item_idx]} — {detail}"
            continue
        raw_when, raw_title, raw_event_id, raw_suffix = parsed_row
        when = re.sub(r"\s+", " ", raw_when).strip()
        title = re.sub(r"\s+", " ", raw_title).strip()
        event_id = raw_event_id.strip()
        suffix = re.sub(r"\s+", " ", raw_suffix).strip()
        label = f"[{title}](#event-{event_id}) — {format_when(when)}"
        if suffix:
            label += f" {suffix}"
        items.append(label)
        current_item_idx = len(items) - 1
    if not items:
        return ""

    total_match = re.search(r"Found\s+(\d+)\s+event", text, re.IGNORECASE)
    total = int(total_match.group(1)) if total_match else len(items)
    lines = [f"I found {total} calendar event{'s' if total != 1 else ''} in that range:"]
    shown = items[:max_items]
    hidden = items[max_items:]
    lines.extend(f"- {item}" for item in shown)
    if hidden:
        hidden_text = "\n".join(f"- {item}" for item in hidden)
        hidden_id = hashlib.sha256(hidden_text.encode("utf-8")).hexdigest()[:12]
        lines.append(
            f"<!-- ody-more-events:{hidden_id}\n{hidden_text}\n-->\n"
            f"[...and {len(hidden)} more events](#events-more-{hidden_id})"
        )
    elif total > len(items):
        lines.append(f"...and {total - len(items)} more events")
    return "\n".join(lines)


def _load_mcp_disabled_map() -> Dict[str, set]:
    """Load per-server disabled tool sets from the database."""
    from core.database import McpServer, SessionLocal
    disabled_map: Dict[str, set] = {}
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


_COMPACT_AGENT_CORE_TOOLS = {
    "bash",
    "python",
    "web_search",
    "web_fetch",
    "read_file",
    "grep",
    "glob",
    "ls",
    "ask_user",
    "update_plan",
}


def _endpoint_lookup_keys(endpoint_url: str) -> List[str]:
    """Candidate ModelEndpoint.base_url keys for a runtime chat URL."""
    raw = (endpoint_url or "").strip()
    keys: List[str] = []

    def add(value: str):
        value = (value or "").strip()
        if value and value not in keys:
            keys.append(value)
        trimmed = value.rstrip("/")
        if trimmed and trimmed not in keys:
            keys.append(trimmed)
        if trimmed and f"{trimmed}/" not in keys:
            keys.append(f"{trimmed}/")

    add(raw)
    try:
        from src.endpoint_resolver import normalize_base
        add(normalize_base(raw))
    except Exception:
        pass
    return keys


_MODEL_TOOL_SURFACE_CACHE: Dict[tuple, tuple[float, str]] = {}


_MODEL_TOOL_SURFACE_TTL = 30.0


def _model_tool_surface_cache_get(key: tuple) -> Optional[str]:
    hit = _MODEL_TOOL_SURFACE_CACHE.get(key)
    if not hit:
        return None
    cached_at, value = hit
    if time.monotonic() - cached_at > _MODEL_TOOL_SURFACE_TTL:
        _MODEL_TOOL_SURFACE_CACHE.pop(key, None)
        return None
    return value


def _configured_model_tool_surface_raw(
    endpoint_url: str,
    model: str,
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
    endpoint_id: Optional[str] = None,
) -> str:
    """The stored preference; router mode only counts while a router answers in time."""
    from src import spec_router

    surface = _stored_model_tool_surface(endpoint_url, model, owner, headers=headers, endpoint_id=endpoint_id)
    if is_ajax_model(model):
        # Ajax has one harness: with its router (the default) or, as "full", without it.
        surface = {"compact": "spec", "full": "compact"}.get(surface, surface)
        return "compact" if surface == "spec" and not spec_router.enabled() else surface
    return "" if surface == "spec" and not spec_router.enabled() else surface


def _stored_model_tool_surface(
    endpoint_url: str,
    model: str,
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
    endpoint_id: Optional[str] = None,
) -> str:
    """Return explicit per-model tool schema preference, if configured."""

    model = str(model or "").strip()
    if not model:
        return ""
    header_key = tuple(sorted(
        (str(k).lower(), str(v)) for k, v in (headers or {}).items()
    ))
    cache_key = (
        str(endpoint_url or ""), model, str(owner or ""), str(endpoint_id or ""),
        header_key,
    )
    # URL-only lookups can match several endpoints; their cache key is built
    # after resolution from the matched endpoint ids so a test or admin change
    # to one endpoint's mode is never masked by another endpoint's stale entry.
    if endpoint_id:
        cached = _model_tool_surface_cache_get(cache_key)
        if cached is not None:
            return cached
    try:
        from core.database import SessionLocal as _SL, ModelEndpoint as _ME

        db = _SL()
        try:
            endpoints = []
            seen_ids = set()
            if endpoint_id:
                query = db.query(_ME).filter(_ME.id == endpoint_id)
                if owner:
                    from src.auth_helpers import owner_filter

                    query = owner_filter(query, _ME, owner)
                endpoints = [row for row in [query.first()] if row is not None]
            if not endpoints:
                for key in _endpoint_lookup_keys(endpoint_url):
                    query = db.query(_ME).filter(_ME.base_url == key)
                    if owner:
                        from src.auth_helpers import owner_filter

                        query = owner_filter(query, _ME, owner)
                    rows = query.all() if hasattr(query, "all") else [query.first()]
                    for row in rows:
                        row_id = getattr(row, "id", None)
                        if row is not None and row_id not in seen_ids:
                            seen_ids.add(row_id)
                            endpoints.append(row)
            if headers is not None and endpoints:
                from src.endpoint_resolver import build_headers, resolve_endpoint_runtime

                expected_headers = {
                    str(key).lower(): str(value)
                    for key, value in (headers or {}).items()
                }
                matched = []
                for candidate in endpoints:
                    runtime_base, api_key = resolve_endpoint_runtime(candidate, owner=owner)
                    candidate_headers = {
                        str(key).lower(): str(value)
                        for key, value in build_headers(api_key, runtime_base).items()
                    }
                    if candidate_headers == expected_headers:
                        matched.append(candidate)
                if matched:
                    endpoints = matched
            resolved_key = (
                str(endpoint_url or ""), model, str(owner or ""),
                ",".join(sorted(str(getattr(endpoint, "id", "")) for endpoint in endpoints)),
                header_key,
            )
            cached = _model_tool_surface_cache_get(resolved_key)
            if cached is not None:
                return cached
            for endpoint in endpoints:
                modes = _parse_model_tool_modes(getattr(endpoint, "model_tool_modes", None))
                mode = _model_tool_mode_for_model(modes, model)
                if mode:
                    _MODEL_TOOL_SURFACE_CACHE[resolved_key] = (time.monotonic(), mode)
                    if endpoint_id:
                        _MODEL_TOOL_SURFACE_CACHE[cache_key] = (time.monotonic(), mode)
                    return mode
        finally:
            db.close()
    except Exception as exc:
        logger.debug("model tool surface lookup failed: %s", exc)
    # With no explicit per-model override, model naming selects one of the two
    # schema profiles. Settings may intentionally override this default.
    mode = ("compact"
            if tool_schema_profile(model) == ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE
            else "")
    # Do not cache the naming fallback: it is cheap to recompute and caching it
    # under a URL/model key can hide a newly added explicit per-model mode.
    return mode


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


def _blocks_before_inference(turn_contract) -> bool:
    """Block missing concrete tools, but let unclassified prose reach the model."""

    return bool(
        turn_contract is not None
        and turn_contract.unavailable
        and "unknown" not in set(turn_contract.capabilities or ())
    )


def _tools_off_note(unavailable, owner=None) -> str:
    """What Ajax is told when the tool for a request is off. Ajax writes the answer, never the app."""
    blocked = set(unavailable or ())
    from src.settings import get_setting
    turned_off = blocked & set(get_setting("disabled_tools", []) or [])
    from src.tool_security import blocked_tools_for_owner
    names = ", ".join(sorted(turned_off or blocked)).replace("private_browser", "the private browser")
    if not turned_off and blocked & (set(WEB_TOOL_NAMES) | {"private_browser", "youtube_tool"}):
        names = "web search"
        fix = "turn on Web search in the chat controls"
    elif blocked & set(blocked_tools_for_owner(owner)):
        fix = "ask an administrator of this server"
    else:
        fix = "turn it on here: [Open Built-in Tools](#settings-tools--builtin-tools)"
    return (f"{names} is off in this chat. Answer from what you know and do what your other tools can do. "
            "Only if the answer depends on something you cannot know without it, such as news, scores, weather, "
            f"prices or who holds a job now, say that you could not check it and that the user can {fix}. "
            "Never make up a result.")


async def _say_when_not_checked(stream, note):
    """Without Web search and without another tool the answer may be out of date: say so under it."""
    text, used_tool = "", False
    web_off = note.startswith(("web search", "web_search"))
    hint = " Turn it on in the chat controls to check." if note.startswith("web search") else ""
    async for chunk in stream:
        if web_off and chunk.startswith("data: {"):
            data = json.loads(chunk[6:])
            used_tool = used_tool or data.get("type") == "tool_start"
            text += str(data.get("delta") or "")
        elif (chunk.startswith("data: [DONE]") and web_off and text.strip() and not used_tool and "web search" not in text.lower()):
            yield "data: " + json.dumps({"delta": f"\n\n*Web search is off, so this may be out of date.{hint}*"}) + "\n\n"
        yield chunk


def _without_tools_that_are_off(turn_contract, unavailable):
    from src.turn_contract import _ACTIVE_CONTRACT
    off = set(unavailable or ())
    contract = replace(
        turn_contract, unavailable=frozenset(), routing_experiment="spec-tool-off",
        required=frozenset(turn_contract.required) - off, offered=frozenset(turn_contract.offered) - off,
        schema_json=tuple(s for s in turn_contract.schema_json if json.loads(s)["function"]["name"] not in off),
        required_read_operation=None)
    _ACTIVE_CONTRACT.set(contract)
    return contract


def _apply_spec_decision_to_contract(turn_contract, picks, decided, disabled_tools, tool_policy, messages=None):
    from src.turn_contract import _ACTIVE_CONTRACT as _spec_active_contract
    disabled = set(disabled_tools or ())
    from src.spec_router import latest_decision
    _spec_decision = latest_decision() or {}
    _spec_choice = _spec_decision.get("choice")
    _spec_direct = (os.getenv("ODYSSEUS_SPEC_MODE", "strict").strip().lower() == "strict"
                                           and decided and _spec_choice == "answer_directly")
    try:
        _mgr = get_mcp_manager()
        mcp_schemas = _mgr.get_all_openai_schemas(_load_mcp_disabled_map()) if _mgr else []
    except Exception:
        mcp_schemas = []
    mcp_names = {(sc.get("function") or {}).get("name") for sc in mcp_schemas}
    if _spec_choice == "ask_user":
        # ask_user = a tool is needed but a detail may be missing: offer Spec's top tool too, so the model
        # can act when the detail is there or ask when it is not.
        _top = _spec_decision.get("top") or []
        if _top:
            picks = set(picks) | {_top[0][0]}
    picks = {(f"mcp__email__{n}" if f"mcp__email__{n}" in mcp_names else n) for n in picks}
    strict = os.getenv("ODYSSEUS_SPEC_MODE", "strict").strip().lower() == "strict"
    base_offered = set(turn_contract.offered)
    # The router sees the full catalog, while this request's policy may
    # deny a tool (for example, a browser turn with Web access switched
    # off). Preserve that conflict as an unavailable contract. Keeping the
    # old empty menu instead lets the model invent a tool result in prose.
    _top = _spec_decision.get("top") or []
    _primary = str(_top[0][0]) if _spec_choice and str(_spec_choice).startswith("t") and _top else ""
    if _primary and f"mcp__email__{_primary}" in mcp_names:
        _primary = f"mcp__email__{_primary}"
    # A policy denial is surfaced even if the router chose outside the
    # base inventory; it never grants access to that tool.
    def _denied(name):
        return (name in disabled
                or (tool_policy is not None and (
                    tool_policy.blocks(name)
                    or (tool_policy.disable_mcp and name.startswith("mcp__")))))
    _unavailable_pick = ""
    if _primary in picks and _denied(_primary):
        _unavailable_pick = _primary
    elif picks and all(_denied(name) for name in picks):
        _unavailable_pick = sorted(picks)[0]
    if _unavailable_pick:
        blocked = replace(
            turn_contract, required=frozenset(), offered=frozenset(),
            unavailable=frozenset({_unavailable_pick}), schema_json=(),
            required_read_operation=None, routing_experiment="spec-policy-denied",
        )
        _spec_active_contract.set(blocked)
        logger.info("[spec-harness] router pick %s unavailable under request policy", _unavailable_pick)
        return blocked
    want = set(picks) - disabled
    if _spec_direct:
        # "Answer directly" has no pick. Show the router's top candidates
        # instead of falling back to the whole menu, so the model has a short
        # list to reach for when the router was wrong to say "just answer".
        for _cand, _cand_p in (_spec_decision.get("top") or [])[:3]:
            _cand = str(_cand)
            if f"mcp__email__{_cand}" in mcp_names:
                _cand = f"mcp__email__{_cand}"
            if _cand in base_offered and not _denied(_cand):
                want.add(_cand)
    _spec_user_text = _extract_last_user_message(messages or []) or ""
    # An explicit email search must keep the search reader even when the
    # router latches onto a neighbouring email family (for example,
    # drafting a reply from the pasted email body).
    if (
        "mcp__email__search_emails" in base_offered
        and not _denied("mcp__email__search_emails")
        and re.search(
            r"\b(?:search|find|look\s+(?:for|through)|check)\b.{0,80}"
            r"\b(?:emails?|mail|inbox|messages?)\b",
            _spec_user_text,
            re.IGNORECASE | re.DOTALL,
        )
    ):
        want.add("mcp__email__search_emails")
    if "mcp__email__search_emails" in want:
        # Search returns headers, not bodies. Keep the read continuation
        # available after search narrowing so the model can open messages.
        want |= {
            name for name in (
                "mcp__email__read_email",
                "mcp__email__download_attachment",
                "mcp__email__list_email_accounts",
            )
            if name in base_offered and not _denied(name)
        }
    from src.clean_agent_preview import whole_email_family
    want |= {name for name in whole_email_family(want & base_offered, base_offered) if not _denied(name)}
    if ("private_browser" in base_offered
            and not _denied("private_browser")
            and re.search(r"private[_ -]?browser", _spec_user_text, re.IGNORECASE)):
        want.add("private_browser")
    # Search is always available in agent mode when the base turn allows
    # it, even if the router chose another tool family for this query.
    if "web_search" in base_offered:
        want.add("web_search")
    # Always-on basics only when the base turn offers them, so the Spec
    # arm never offers a tool the base arm would not.
    if not _spec_direct:
        want |= {"ask_user", "update_plan"} & base_offered
    if not (strict and decided):
        want |= base_offered
    want &= base_offered
    if not want:
        logger.info("[spec-harness] router picks %s outside base offered %s; base contract kept",
                    sorted(picks), sorted(base_offered))
        return turn_contract
    offer = want & base_offered & set(turn_contract.executable)
    # A router may narrow the menu only when every existing obligation
    # remains satisfiable. It cannot redefine the user's requested work.
    required_read = getattr(turn_contract, "required_read_operation", None)
    if (not set(turn_contract.required) <= offer or turn_contract.unavailable
            or (required_read is not None and required_read.tool not in offer)):
        return turn_contract
    by_name = {}
    for sc in list(FUNCTION_TOOL_SCHEMAS) + list(mcp_schemas):
        nm = (sc.get("function") or {}).get("name")
        if nm in offer and nm not in by_name:
            by_name[nm] = sc
    for sc in turn_contract.schemas():
        nm = (sc.get("function") or {}).get("name")
        if nm in offer:
            by_name[nm] = sc
    if not by_name and not _spec_direct:
        logger.info("[spec-harness] router picks %s not executable this turn; contract kept", sorted(picks))
        return turn_contract
    # Required tools and the required read carry over unchanged: harness
    # completion logic keys on them (e.g. a calendar list is a read, not an
    # effect that may end with "Done."). If one lost its schema, contract
    # validation fails and the original contract is retained below.
    new = replace(
        turn_contract, offered=frozenset(by_name),
        schema_json=tuple(json.dumps(by_name[n], ensure_ascii=False, sort_keys=True) for n in sorted(by_name)),
        routing_experiment="spec-router")
    _spec_active_contract.set(new)
    logger.info("[spec-harness] contract replaced by router: offered=%s (was %s, decided=%s)",
                sorted(by_name), sorted(turn_contract.offered), decided)
    return new


def _spec_round_contract(turn_contract, routed, model):
    """Keep the full menu when tools are picked before each step instead.

    A pick the request policy blocks still ends the turn with a clear reply.
    """
    from src.ajax_model import round_granularity
    if (routed is turn_contract or not round_granularity(model)
            or getattr(routed, "routing_experiment", "") in {"spec-policy-denied", "spec-web-off"}):
        return routed
    from src.turn_contract import _ACTIVE_CONTRACT
    _ACTIVE_CONTRACT.set(turn_contract)
    return turn_contract


def _spec_router_menu(turn_contract):
    """Router catalog, shortlisted to this turn's tools when it is over the router limit."""
    try:
        from src.spec_router import fit_router_schemas
        available = (set(getattr(turn_contract, "offered", ()) or ())
                     | set(getattr(turn_contract, "executable", ()) or ()))
        # The WhatsApp tools would use up the router's options for everybody, so
        # they are in the menu only for a user who has an account.
        catalog = [schema for schema in FUNCTION_TOOL_SCHEMAS
                   if schema["function"]["name"] not in WHATSAPP_TOOLS - available]
        return fit_router_schemas(catalog, available)
    except Exception:
        return FUNCTION_TOOL_SCHEMAS


def _spec_keep_pre_router_contract(turn_contract, owner):
    """Remember the un-narrowed contract for a full-access owner (else clear it)."""
    try:
        from src.turn_contract import _PRE_ROUTER_CONTRACT
        _PRE_ROUTER_CONTRACT.set(turn_contract if _spec_full_access_owner(owner) else None)
    except Exception:
        pass


def _spec_full_access_owner(owner):
    """Trusted owner with Settings > full access (False when that setting is absent)."""
    try:
        from src.clean_agent_preview import preview_admin_full_access_enabled
        return bool(preview_admin_full_access_enabled(owner))
    except Exception:
        return False


async def _spec_router_contract_async(turn_contract, messages, disabled_tools, endpoint_url, model, owner, headers,
                                      tool_policy=None):
    """Asynchronous non-blocking turn contract routing."""
    from src import spec_router as _router_context
    if hasattr(_router_context, "clear_decision"):
        _router_context.clear_decision()
    _spec_keep_pre_router_contract(None, None)
    if (turn_contract is None
            or getattr(turn_contract, "routing_experiment", "") in {"spec-router", "spec-policy-denied"}
            or (tool_policy is not None and tool_policy.block_all_tool_calls)
            or set(turn_contract.offered) == {"private_browser"}):
        return turn_contract
    if os.getenv("ODYSSEUS_SPEC_MODE", "strict").strip().lower() not in {"strict", "additive"}:
        return turn_contract
    try:
        if _configured_model_tool_surface_raw(endpoint_url, model, owner, headers=headers) != "spec":
            return _short_menu_contract(turn_contract, messages, endpoint_url, model, owner, headers)
    except Exception:
        return turn_contract
    try:
        from src.spec_router import can_answer_from_memory_async
        from src.spec_router import spec_route_tools_async as _spec_route_tools_early_async
        question = _extract_last_user_message(messages)
        picks, decided = await _spec_route_tools_early_async(
            question, _spec_router_menu(turn_contract), set(), messages, return_decision=True)
        # The router shapes the visible menu for everyone. For a full-access
        # owner the un-narrowed contract is kept aside so an off-menu call is
        # still admitted at the enforcement point (seen != allowed).
        _spec_keep_pre_router_contract(turn_contract, owner)
        routed = _apply_spec_decision_to_contract(
            turn_contract, picks, decided, disabled_tools, tool_policy, messages)
        if (getattr(routed, "routing_experiment", "") == "spec-policy-denied"
                and set(routed.unavailable) == {"web_search"}
                and set(turn_contract.capabilities or ()) <= {"unknown"}
                and await can_answer_from_memory_async(question, messages)):
            # The router also picks web search for plain knowledge ("Who wrote Hamlet?"). With Web search off the
            # model answers that by itself, without tools: it would only look for the answer in files and calendars.
            from src.turn_contract import _ACTIVE_CONTRACT
            routed = replace(routed, unavailable=frozenset(), routing_experiment="spec-web-off")
            _ACTIVE_CONTRACT.set(routed)
        return _spec_round_contract(turn_contract, routed, model)
    except Exception as exc:
        logger.warning("[spec-harness] router failed; retaining original contract: %s", exc)
        return turn_contract


_EVERYDAY_TOOLS = frozenset(_COMPACT_AGENT_CORE_TOOLS) | {
    "manage_notes", "manage_calendar", "manage_tasks", "manage_memory", "create_document",
    "list_emails", "search_emails", "read_email", "draft_email", "draft_email_reply",
}


def _short_menu_contract(turn_contract, messages, endpoint_url, model, owner, headers):
    """A shorter menu while the router is too slow to pick one; the full one needs the memory that is missing."""
    from src import spec_router
    if (not spec_router.paused_as_slow() or not is_ajax_model(model)
            or _stored_model_tool_surface(endpoint_url, model, owner, headers=headers) == "full"
            or turn_contract.unavailable):
        return turn_contract
    from src.clean_agent_preview import canonical, whole_email_family
    from src.tool_index import ToolIndex
    from src.turn_contract import _ACTIVE_CONTRACT
    offered = set(turn_contract.offered)
    hinted = ToolIndex.hinted_tools(_extract_last_user_message(messages) or "")
    wanted = _EVERYDAY_TOOLS | hinted | spec_router.prior_tool_names(messages)
    keep = {name for name in offered if name in wanted or canonical(name) in wanted} | set(turn_contract.required)
    if hinted & {"read_email", "send_email"}:
        keep |= whole_email_family({"read_email"}, offered)
    read = turn_contract.required_read_operation
    if read is not None:
        keep.add(read.tool)
    if keep >= offered:
        return turn_contract
    short = replace(
        turn_contract, offered=frozenset(keep), routing_experiment="spec-router",
        schema_json=tuple(text for text in turn_contract.schema_json
                          if json.loads(text)["function"]["name"] in keep))
    _spec_keep_pre_router_contract(turn_contract, owner)
    _ACTIVE_CONTRACT.set(short)
    logger.info("The router is too slow: offering %d of %d tools", len(keep), len(offered))
    return short


class NotAnAjaxTurn(Exception):
    """The router left the compact tool menu; the canonical engine answers."""


async def stream_ajax_turn(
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
    external_origin_seen: Optional[bool] = None,
    inherited_sources: tuple = (),
    own_data_read: bool = False,
    delegated_credential: bool = False,
    exact_approval: Optional[ExactToolApproval] = None,
    client_runtime_context: Optional[Dict[str, Any]] = None,
    _is_teacher_run: bool = False,
    history_session=None,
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
    disabled_tools = set(disabled_tools or ())
    if delegated_credential:
        disabled_tools.update(delegated_credential_blocked_tools())
        if tool_policy is not None:
            tool_policy = replace(tool_policy, disabled_tools=frozenset(
                set(tool_policy.disabled_tools) | disabled_tools))

    if plan_mode:
        disabled_tools.update(plan_mode_disabled_tools())

    from src.tool_capabilities import delegated_tool_is_blocked
    _caller_hard_denials = frozenset(disabled_tools | (
        set(tool_policy.all_disabled_names()) if tool_policy else set()
    ))

    # Ajax_jev driver: the Spec router picks every step (src/spec_driver.py).
    if (os.getenv("ODYSSEUS_SPEC_MODE", "").strip().lower() == "driver"
            and not (tool_policy and tool_policy.block_all_tool_calls)
            and _configured_model_tool_surface_raw(endpoint_url, model, owner, headers=headers) == "spec"):
        yield 'data: ' + json.dumps({"delta": "Spec driver mode is unavailable because its authority and completion checks are not supported. No action was performed."}) + '\n\n'
        yield 'data: [DONE]\n\n'
        return

    base_contract = turn_contract
    tools_off_note = ""
    turn_contract = await _spec_router_contract_async(
        turn_contract, messages, disabled_tools, endpoint_url, model, owner, headers,
        tool_policy=tool_policy)
    if (turn_contract is not None
            and getattr(turn_contract, "routing_experiment", "") == "spec-policy-denied"):
        tools_off_note = _tools_off_note(turn_contract.unavailable, owner)
        turn_contract = _without_tools_that_are_off(
            base_contract, set(base_contract.unavailable) | set(turn_contract.unavailable))

    try:
        _spec_turn = _configured_model_tool_surface_raw(endpoint_url, model, owner, headers=headers) == "spec"
    except Exception:
        _spec_turn = False
    # Without a turn contract (scheduled, skill and monitor runs) no Spec
    # routing applies; the turn runs on the compact surface as usual.
    if _spec_turn and _blocks_before_inference(turn_contract):
        tools_off_note = _tools_off_note(turn_contract.unavailable, owner)
        turn_contract = _without_tools_that_are_off(turn_contract, turn_contract.unavailable)

    if is_compact_preview_contract(turn_contract):
        from src.clean_agent_preview import stream_preview
        from src.ajax_model import is_ajax_model
        from src.clean_agent_preview import with_ajax_workspace_files
        from src.turn_attachments import staged_attachments
        turn_contract = with_ajax_workspace_files(
            turn_contract, model, workspace, set(disabled_tools) | _caller_hard_denials, tool_policy, owner)
        from src.turn_contract import _ACTIVE_CONTRACT
        _ACTIVE_CONTRACT.set(turn_contract)
        with staged_attachments(uploaded_files if is_ajax_model(model) else None, workspace) as turn_files:
            async for chunk in _say_when_not_checked(stream_preview(
                endpoint_url=endpoint_url, model=model, messages=messages, headers=headers,
                turn_contract=turn_contract, session_id=session_id, owner=owner,
                disabled_tools=set(disabled_tools) | _caller_hard_denials, tool_policy=tool_policy,
                active_document=active_document,
                active_email=active_email,
                history_session=history_session,
                external_untrusted_context_seen=external_untrusted_context_seen,
                external_origin_seen=external_origin_seen,
                inherited_sources=inherited_sources,
                own_data_read=own_data_read,
                tools_off_note=tools_off_note,
                workload=workload,
                delegated_credential=delegated_credential,
                workspace=workspace,
                client_runtime_context=client_runtime_context,
                external_tool_schemas=external_tool_schemas,
                max_tokens=max_tokens,
                max_rounds=max_rounds,
                max_tool_calls=max_tool_calls,
                temperature=temperature,
                # The route's prepared, typed context window; the compact runtime
                # must not resolve it a second time.
                context_resolution=context_resolution,
                uploaded_files=turn_files,
                files_attached=bool(uploaded_files),
            ), tools_off_note):
                yield chunk
        return
    raise NotAnAjaxTurn
