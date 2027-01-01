"""Lay out a request so a model server can reuse the previous one's work.

Model servers keep the processed prompt of the last request and continue from the
first byte that differs. Local servers spend seconds to minutes on what follows
that byte, and hosted ones bill it at the full rate. Two things used to change
near the start of every request: the clock, and context retrieved for the newest
message. Here the clock is derived from stored timestamps, so a later request
repeats it, and retrieved context sits beside the message it was retrieved for.

Every function returns a new list and leaves its input alone.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from src import user_time

# Reference blocks that stay the same between turns and can precede the history.
_STEADY_SOURCES = frozenset({"available skills index", "persona memory: continuity notes"})
_CLOCK_PREFIX = "[Context — current date/time"
# A stored time this close to now belongs to the turn being answered. An older one
# means the turn is being regenerated, and the model needs the actual time.
_SENT_JUST_NOW = timedelta(minutes=2)


def _is_user_turn(message: dict[str, Any]) -> bool:
    if message.get("role") != "user" or message.get("_agent_injected"):
        return False
    metadata = message.get("metadata") or {}
    return not (metadata.get("trusted") is False and metadata.get("source"))


def _is_retrieved(message: dict[str, Any]) -> bool:
    metadata = message.get("metadata") or {}
    return (message.get("role") == "user" and metadata.get("trusted") is False
            and bool(metadata.get("source")) and metadata["source"] not in _STEADY_SOURCES)


def _sent_at(message: dict[str, Any]) -> datetime | None:
    raw = (message.get("metadata") or {}).get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        sent = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return sent if sent.tzinfo else sent.replace(tzinfo=timezone.utc)


def _has_clock(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, str) and content.startswith(_CLOCK_PREFIX)


def retrieved_context_beside_latest_turn(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Move context retrieved for the newest message from before the history to it."""
    turns = [index for index, message in enumerate(messages) if _is_user_turn(message)]
    if len(turns) < 2:
        return list(messages)
    first, latest = turns[0], turns[-1]
    retrieved = [message for message in messages[:first] if _is_retrieved(message)]
    steady = [message for message in messages[:first] if not _is_retrieved(message)]
    return [*steady, *messages[first:latest], *retrieved, *messages[latest:]]


def with_time_context(messages: list[dict[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """Say when each user turn was sent, in words a later request will repeat.

    The first turn and the first of each day get the full date and scheduling
    guidance. Later turns get the time alone, and only once the minute has changed.
    """
    if any(_has_clock(message) for message in messages):
        return list(messages)
    now = now or datetime.now(timezone.utc)
    turns = [index for index, message in enumerate(messages) if _is_user_turn(message)]
    if not turns:
        return [*messages, _clock(now)]

    result: list[dict[str, Any]] = []
    shown: datetime | None = None
    for index, message in enumerate(messages):
        if message.get("role") == "user" and index in turns:
            sent = _sent_at(message)
            if index == turns[-1] and (sent is None or abs(now - sent) > _SENT_JUST_NOW):
                sent = now
            if sent is not None:
                local = user_time.now_user_local(sent)
                if shown is None or (local.date(), local.utcoffset()) != (shown.date(), shown.utcoffset()):
                    result.append(_clock(sent))
                elif (local.hour, local.minute) != (shown.hour, shown.minute):
                    result.append(_injected({
                        "role": "user", "content": f"[Context: it is now {user_time.clock_label(local)}]"}))
                shown = local
        result.append(message)
    return result


def _clock(moment: datetime) -> dict[str, Any]:
    return _injected(user_time.current_datetime_context_message(moment))


def _injected(message: dict[str, Any]) -> dict[str, Any]:
    """Mark a message as scaffolding, so it is never taken for the user's own turn."""
    return {**message, "_agent_injected": "context"}
