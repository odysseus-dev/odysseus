"""Merge saved memories that say the same thing, without losing any.

A model may point out what overlaps. It cannot delete: the text of a merged
entry moves into the history of the entry that stays. Each result is applied to
the entries as they are then, because people keep talking while a model thinks.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
from typing import Any, Optional

from services.memory.facts import adds_detail, content_words, same_fact, shared_words
from services.memory.remember import index_id
from src.memory import MemoryStoreUnreadable, absorb_memory, rewrite_memory
from src.text_helpers import strip_closed_think_blocks

logger = logging.getLogger(__name__)

Memory = dict[str, Any]
Ask = Callable[[list[dict]], Awaitable[str]]

# One request to the model holds at most this many entries.
BATCH_ENTRIES = 40
GROUP_ENTRIES = 12
_TEXT_CHARS = 500

TIDY_PROMPT = """\
Below are saved facts about one user, in groups that may overlap. Each line has a number, the date it was saved and the fact.

Find lines that say the same thing, and older lines that a newer line makes out of date.
Return only JSON: {"merges": [{"keep": 4, "drop": [1], "text": "the fact as it is now"}]}

- "keep" is normally the newest line. "text" keeps every detail that is still true. Leave "text" out if the kept line is already right.
- Facts that are only related stay separate. "Speaks Portuguese" and "Speaks English" are two facts.
- Never add anything that the lines do not say. If nothing overlaps, return {"merges": []}."""


@dataclass(frozen=True)
class Merge:
    keep: Memory
    drop: tuple[Memory, ...]
    text: Optional[str] = None


def _entries(rows: Iterable[Any]) -> list[Memory]:
    return [row for row in rows or () if isinstance(row, dict)]


def fingerprint(entries: Iterable[Any]) -> str:
    """Changes with any added, edited or deleted memory, and not with their order."""
    digest = hashlib.sha256()
    fields = ("owner", "id", "text", "category")
    for record in sorted(json.dumps([e.get(field) for field in fields]) for e in _entries(entries)):
        digest.update(record.encode("utf-8"))
    return digest.hexdigest()


def _state_path(manager) -> str:
    return os.path.join(os.path.dirname(manager.memory_file), "memory_tidy_state.json")


def _load_state(manager) -> dict:
    try:
        with open(_state_path(manager), encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_state(manager, owner: str, value: str) -> None:
    from core.atomic_io import atomic_write_json, store_transaction

    @store_transaction(lambda: _state_path(manager))
    def update():
        atomic_write_json(_state_path(manager), {**_load_state(manager), owner: {"fingerprint": value}}, indent=2)

    try:
        update()
    except OSError as error:
        logger.warning("Could not store the state of the memory tidy: %s", error)


def _worth(entry: Memory) -> tuple:
    return (bool(entry.get("pinned")), entry.get("source") == "user", int(entry.get("uses") or 0),
            int(entry.get("timestamp") or 0))


def obvious_merges(entries: list[Memory]) -> list[Merge]:
    """Repeated statements, and statements that another one contains."""
    kept: list[Memory] = []
    dropped: dict[int, list[Memory]] = defaultdict(list)
    for entry in entries:
        text = str(entry.get("text") or "")
        for index, other in enumerate(kept):
            older = str(other.get("text") or "")
            if same_fact(text, older):
                better = entry if _worth(entry) > _worth(other) else other
            elif adds_detail(text, older):
                better = entry
            elif adds_detail(older, text):
                better = other
            else:
                continue
            dropped[index].append(other if better is entry else entry)
            kept[index] = better
            break
        else:
            kept.append(entry)
    return [Merge(kept[index], tuple(others)) for index, others in dropped.items()]


def related_groups(entries: list[Memory]) -> list[list[Memory]]:
    """Entries that share enough uncommon words to be worth a look."""
    # A short stem is enough to bring candidates together.
    stems = [{word[:5] for word in content_words(entry.get("text"))} for entry in entries]
    where = defaultdict(list)
    for index, own in enumerate(stems):
        for stem in own:
            where[stem].append(index)
    weight = {stem: math.log(1 + len(entries) / len(found)) for stem, found in where.items()}
    shared: dict[tuple[int, int], float] = defaultdict(float)
    for stem, found in where.items():
        if len(found) <= 40:
            for position, left in enumerate(found):
                for right in found[position + 1:]:
                    shared[left, right] += weight[stem]
    total = [sum(weight[stem] for stem in own) for own in stems]
    group = list(range(len(entries)))

    def root(index: int) -> int:
        while group[index] != index:
            index = group[index]
        return index

    size = [1] * len(entries)
    for (left, right), common in sorted(shared.items(), key=lambda item: -item[1]):
        if common < 0.3 * min(total[left], total[right]):
            continue
        a, b = root(left), root(right)
        if a != b and size[a] + size[b] <= GROUP_ENTRIES:
            group[b] = a
            size[a] += size[b]
    found = defaultdict(list)
    for index, entry in enumerate(entries):
        found[root(index)].append(entry)
    return [members for members in found.values() if len(members) > 1]


def _batches(groups: list[list[Memory]]) -> list[list[list[Memory]]]:
    batches: list[list[list[Memory]]] = []
    room = 0
    for members in groups:
        if len(members) > room:
            batches.append([])
            room = BATCH_ENTRIES
        batches[-1].append(members)
        room -= len(members)
    return batches


def _day(entry: Memory) -> str:
    try:
        return datetime.fromtimestamp(int(entry.get("timestamp") or 0), timezone.utc).date().isoformat()
    except (OverflowError, OSError, TypeError, ValueError):
        return "unknown"


def _question(groups: list[list[Memory]]) -> tuple[list[dict], dict[int, Memory]]:
    numbered: dict[int, Memory] = {}
    lines = []
    for members in groups:
        for entry in sorted(members, key=lambda entry: entry.get("timestamp") or 0):
            numbered[len(numbered) + 1] = entry
            text = " ".join(str(entry["text"]).split())[:_TEXT_CHARS]
            lines.append(f"{len(numbered)}. ({_day(entry)}) {text}")
        lines.append("")
    return [{"role": "system", "content": TIDY_PROMPT}, {"role": "user", "content": "\n".join(lines).strip()}], numbered


def _json_object(raw: str) -> dict | None:
    text = strip_closed_think_blocks(raw or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _number(value: Any) -> int | None:
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return value if type(value) is int else None


def read_merges(raw: str, numbered: dict[int, Memory]) -> list[Merge] | None:
    """The merges in a model's answer that hold up. None if there is no answer in it."""
    answer = _json_object(raw)
    if answer is None or not isinstance(answer.get("merges"), list):
        return None
    merges, used = [], set()
    for item in answer["merges"]:
        if not isinstance(item, dict):
            continue
        keep = _number(item.get("keep"))
        listed = item.get("drop") if isinstance(item.get("drop"), list) else [item.get("drop")]
        if keep not in numbered or keep in used:
            continue
        kept = numbered[keep]
        # Lines without a word in common are not about the same fact, whatever the model says.
        drop = [number for number in dict.fromkeys(map(_number, listed))
                if number in numbered and number != keep and number not in used
                and shared_words(numbered[number]["text"], kept["text"])]
        if not drop:
            continue
        used.update([keep, *drop])
        source = " ".join(str(numbered[number]["text"]) for number in (keep, *drop))
        text = " ".join(str(item.get("text") or "").split())
        invented = content_words(text) - content_words(source)
        if not text or len(kept["text"]) > _TEXT_CHARS or len(text) > len(source) or len(invented) > 2 or any(
                any(char.isdigit() for char in word) for word in invented):
            text = None
        merges.append(Merge(kept, tuple(numbered[number] for number in drop), text))
    return merges


def _unique_records(rows: list[Memory]) -> dict[str, Memory]:
    # The vector store uses the id alone, even for an owner-scoped tidy.
    unique = {}
    duplicates = set()
    for entry in _entries(rows):
        key = entry.get("id")
        if not isinstance(key, str) or not key.strip():
            continue
        if key in unique:
            duplicates.add(key)
        unique[key] = entry
    for key in duplicates:
        del unique[key]
    return unique


def _by_owner(entries: Iterable[Memory]) -> list[list[Memory]]:
    groups = defaultdict(list)
    for entry in entries:
        groups[entry.get("owner")].append(entry)
    return list(groups.values())


def _merge_comparable(row: Memory) -> tuple[Any, ...]:
    """Fields whose change invalidates a pending merge decision."""
    return (
        row.get("owner"),
        row.get("id"),
        row.get("text"),
        row.get("category"),
        row.get("history"),
    )


def apply_merges(stored: list[Memory], merges: list[Merge]) -> tuple[list[str], list[Memory]]:
    """Change the stored entries. Returns removed ids and surviving entries of committed merges."""
    current = _unique_records(stored)
    gone, kept = [], []
    removed = set()
    for merge in merges:
        # A rewrite can depend on every input. Reject the entire merge if
        # any member changed while the model was answering.
        members = (merge.keep, *merge.drop)
        if not merge.drop or any(
            row.get("owner") != merge.keep.get("owner")
            or row["id"] not in current
            or _merge_comparable(current[row["id"]]) != _merge_comparable(row)
            for row in members
        ):
            continue
        if len({row["id"] for row in members}) != len(members):
            continue
        keep = current[merge.keep["id"]]
        for seen in merge.drop:
            entry = current.pop(seen["id"])
            removed.add(id(entry))
            absorb_memory(keep, entry)
            gone.append(entry["id"])
        if merge.text and merge.text != keep["text"]:
            rewrite_memory(keep, merge.text, reason="merged")
        kept.append(keep)
    stored[:] = [row for row in stored if id(row) not in removed]
    return gone, kept


def ask_model(candidates: list[tuple], owner: str | None) -> Ask:
    """Send a question to the first of these models that answers."""
    async def ask(messages: list[dict]) -> str:
        from src.llm_core import llm_call_async_with_fallback
        from src.utility_effort import effort_for_call

        def effort(_index, url, model, _headers) -> dict:
            chosen = effort_for_call(url, model, owner)
            return {"kwargs": {"reasoning_effort": chosen, "thinking_mode": None if chosen else "off"}}

        return await llm_call_async_with_fallback(
            candidates, messages=messages, temperature=0.0,
            # Some models think even when asked not to, and that counts too.
            max_tokens=8192, timeout=120, candidate_request_factory=effort,
        )
    return ask


async def tidy_memories(manager, vector, ask: Ask | None, *, owner: str | None,
                        belongs: Callable[[Memory], bool] | None = None) -> dict[str, Any]:
    """Merge what overlaps among one owner's memories.

    ``ask`` sends messages to a model and returns its answer; without it only
    obvious repetitions are merged. ``belongs`` selects the entries when the
    owner's name alone does not, as in an install without sign-in.

    Raises :class:`MemoryStoreUnreadable` only when nothing was merged yet.
    """
    merged: list[str] = []
    result: dict[str, Any] = {"before": 0, "after": 0, "merged": merged}
    try:
        result = await _tidy(manager, vector, ask, result, owner=owner, belongs=belongs)
    except MemoryStoreUnreadable as error:
        if not merged:
            raise
        logger.error("Memory tidy: stopped after %d merges: %s", len(merged), error)
        result.update(after=result["before"] - len(merged), incomplete=True)
    if vector is not None and vector.healthy:
        # Index updates are best effort, so one that failed is made up for here,
        # also when there was nothing to merge.
        try:
            await asyncio.to_thread(vector.repair, manager.load_all_for_update)
        except Exception as error:
            logger.warning("Memory tidy: the search index was not checked: %s", error)
    return result


async def _tidy(manager, vector, ask: Ask | None, result: dict[str, Any], *, owner: str | None,
                belongs: Callable[[Memory], bool] | None) -> dict[str, Any]:
    """Fills ``result`` as it goes, so the caller knows what was saved when this stops early."""
    key = owner or ""
    merged = result["merged"]

    def mine() -> tuple[list[Memory], list[Memory]]:
        rows = manager.load_all_for_update()
        unique = _unique_records(rows)
        entries = [e for e in _entries(rows) if str(e.get("text") or "").strip()
                   and (belongs(e) if belongs else owner is None or e.get("owner") == owner)]
        return entries, [e for e in entries if isinstance(e.get("id"), str) and unique.get(e["id"]) is e]

    def commit(merges: list[Merge]) -> None:
        if not merges:
            return
        gone, kept = manager.change(lambda stored: apply_merges(stored, merges))
        if len(gone) != sum(len(merge.drop) for merge in merges):
            result["incomplete"] = True
        for memory_id in gone:
            del expected[memory_id]
        merged.extend(gone)
        rewritten = [entry for entry in kept if expected[entry["id"]]["text"] != entry["text"]]
        for entry in kept:
            expected[entry["id"]] = entry
        if vector is not None and vector.healthy:
            for memory_id in gone:
                index_id(vector, manager, memory_id)
            for entry in rewritten:
                index_id(vector, manager, entry["id"])

    entries, eligible = mine()
    result.update(before=len(entries), after=len(entries))
    if not entries:
        return result
    if len(eligible) != len(entries):
        result["incomplete"] = True
    elif (_load_state(manager).get(key) or {}).get("fingerprint") == fingerprint(entries):
        return {**result, "already_tidy": True}

    # Advance only the snapshot we actually examined, by our own committed edits.
    expected = {entry["id"]: entry for entry in eligible}
    commit([merge for group in _by_owner(eligible) for merge in obvious_merges(group)])
    if ask is not None:
        batches = (batch for group in _by_owner(expected.values()) for batch in _batches(related_groups(group)))
        for groups in batches:
            messages, numbered = _question(groups)
            try:
                merges = read_merges(await ask(messages), numbered)
            except Exception as error:  # the obvious part is done, and the rest can wait
                logger.warning("Memory tidy: the model did not answer: %s", error)
                merges = None
            if merges is None:
                result["error"] = "no_answer"
                continue
            commit(merges)
    left, eligible = mine()
    result["after"] = len(left)
    checked = fingerprint(expected.values())
    if len(eligible) != len(left) or fingerprint(left) != checked:
        result["incomplete"] = True
    if ask is not None and "error" not in result and not result.get("incomplete"):
        _save_state(manager, key, checked)
    return result
