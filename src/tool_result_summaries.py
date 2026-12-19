"""Shared deterministic list renderers used by both agent coordinators."""

import collections
import hashlib
import json
import re
from datetime import datetime
from urllib.parse import quote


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
        item_pre = re.match(r"^\s*-\s+\[([^\]]+)\]\s+`([^`]+)`\s+[\u2014-]\s+", line)
        if item_pre and line[item_pre.end():].strip():
            category = item_pre.group(1).strip()
            memory_id = item_pre.group(2).strip()
            text = " ".join(line[item_pre.end():].split())
            row = f"- [{category} {memory_id}](#memory-{quote(memory_id, safe='')}) \u2014 {text}"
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

        from src.user_time import _clock_label

        def time_label(dt: datetime) -> str:
            return _clock_label(dt)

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
                    items[current_item_idx] = f"{items[current_item_idx]} \u2014 {detail}"
            continue
        raw_when, raw_title, raw_event_id, raw_suffix = parsed_row
        when = re.sub(r"\s+", " ", raw_when).strip()
        title = re.sub(r"\s+", " ", raw_title).strip()
        event_id = raw_event_id.strip()
        suffix = re.sub(r"\s+", " ", raw_suffix).strip()
        label = f"[{title}](#event-{event_id}) \u2014 {format_when(when)}"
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
