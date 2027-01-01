"""Put one statement about the user into the store.

Every way in uses this: the learning after a chat, the memory page, the
assistant's tool and the memory MCP server. A repeated statement is not stored
twice, and one that changes an earlier statement takes its place and keeps the
earlier text in the history of the entry.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any, Literal, Optional

from services.memory.facts import adds_detail, fuller_name, is_addition, same_fact, same_name, shared_words, updates
from src.memory import rewrite_memory

logger = logging.getLogger(__name__)

Memory = dict[str, Any]


@dataclass(frozen=True)
class Kept:
    entry: Memory
    outcome: Literal["added", "changed", "known"]
    earlier: str = ""


def belongs_to(entry: Any, owner: Optional[str]) -> bool:
    """Without an owner (sign-in is off) there is one person, and everything is theirs."""
    return isinstance(entry, dict) and (not owner or entry.get("owner") == owner)


def keep_statement(entries: list[Memory], new: Memory, *, said: str = "", replaces: Optional[str] = None) -> Kept:
    """Bring ``entries`` up to date with the entry ``new``.

    ``said`` is what the user wrote, and ``replaces`` the id of the entry that a
    model takes for the earlier version. That needs a word in common.
    """
    text = new["text"]
    own = [entry for entry in entries if belongs_to(entry, new.get("owner")) and entry.get("text")]
    for entry in own:
        if same_fact(text, entry["text"]) or adds_detail(entry["text"], text) or same_name(text, entry["text"]):
            return Kept(entry, "known")
    older = next((entry for entry in own if replaces and entry.get("id") == replaces
                  and shared_words(text, entry["text"]) and not is_addition(said)), None)
    older = older or next((entry for entry in own if fuller_name(text, entry["text"])), None)
    older = older or next((entry for entry in own if updates(text, entry["text"], said)
                           or adds_detail(text, entry["text"])), None)
    if older is None:
        entries.append(new)
        return Kept(new, "added")
    earlier = older["text"]
    rewrite_memory(older, text, reason="changed", category=new.get("category"))
    if new.get("session_id"):
        older["session_id"] = new["session_id"]
    return Kept(older, "changed", earlier)


def index_memory(vector: Any, entry: Memory) -> None:
    """The JSON store is the source of truth. A failed index write only costs recall by meaning."""
    if vector is None or not getattr(vector, "healthy", True):
        return
    try:
        vector.add(entry["id"], entry["text"])
    except Exception as error:
        logger.warning("Memory vector add failed for %s: %s", entry["id"], error)


def index_id(vector: Any, manager: Any, memory_id: str) -> None:
    """Bring the index in line with what is stored under one id, after a change or a deletion.

    The index is shared by all accounts and holds one text per id. An id that
    two entries share is left out, as the index repair does.
    """
    if vector is None or not getattr(vector, "healthy", True):
        return
    from src.memory_vector import MemoryVectorStore

    try:
        if isinstance(vector, MemoryVectorStore):
            vector.repair(manager.load_all_for_update, memory_id=memory_id)
            return
        stored = [entry for entry in manager.load_all_for_update() if entry.get("id") == memory_id]
    except Exception as error:
        logger.warning("Memory index refresh failed for %s: %s", memory_id, error)
        return
    if len(stored) == 1:
        index_memory(vector, stored[0])
        return
    try:
        vector.remove(memory_id)
    except Exception as error:
        logger.warning("Memory vector removal failed for %s: %s", memory_id, error)


def announce(owner: Optional[str], count: int = 1) -> None:
    """Count new or changed memories towards the automatic tidy."""
    try:
        from src.event_bus import fire_event
        for _ in range(count):
            fire_event("memory_added", owner)
    except Exception:
        logger.debug("memory_added event dispatch failed", exc_info=True)


def remember(manager: Any, vector: Any, text: str, *, owner: Optional[str], category: str = "fact",
             source: str = "user", chat: Optional[str] = None,
             prepare: Optional[Callable[[Memory], None]] = None) -> Kept:
    """Store what somebody asked to remember."""
    new = manager.add_entry(text, source=source, category=category, owner=owner)
    if chat:
        new["session_id"] = chat
    if prepare:
        prepare(new)
    kept = manager.change(lambda entries: keep_statement(entries, new, said=text))
    if kept.outcome != "known":
        index_id(vector, manager, kept.entry["id"])
        announce(owner)
    return kept
