"""Keep the tool list a model sees steady across the turns of one chat.

Permissions are worked out from each request, so the tools and actions it may use
differ slightly from turn to turn. Chat templates put the tool list first, so any
difference made the model server process the whole conversation again.

A tool shown earlier in the chat therefore stays listed. Listing is not permission:
each call is still checked against what this request may use, and tools removed by
policy, account or connection disappear at once.

New chats share the start of the list too: tools that every request gets come first,
those whose presence or actions depend on the request come last.

All tools together are longer than many local models can read. A model with a small
context is shown as many as fit: first those the message points to, then those used or
shown before, so that the list only changes when another tool is needed.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
import copy
import json
import re
import sys
from typing import Any

Schema = dict[str, Any]


def _name(schema: Mapping[str, Any]) -> str:
    return schema["function"]["name"]


def menu_order(schema: Mapping[str, Any]) -> tuple[int, str]:
    """Sort key: what changes least from request to request comes first."""
    from backend.agent.capabilities import CANONICAL_OBSERVATION_MANAGERS, canonical_observation_tools

    name = _name(schema)
    if name in CANONICAL_OBSERVATION_MANAGERS:
        return 1, name
    return (0 if name in canonical_observation_tools(workspace_bound=False) else 2), name


def _actions(schema: Mapping[str, Any]) -> list[str] | None:
    properties = (schema["function"].get("parameters") or {}).get("properties") or {}
    return (properties.get("action") or {}).get("enum")


def _without_action_choice(schema: Schema) -> Schema:
    """The parts of a schema that narrowing it to some actions leaves alone."""
    schema = copy.deepcopy(schema)
    parameters = schema["function"]["parameters"]
    parameters["properties"].pop("command", None)
    parameters["properties"]["action"].pop("enum")
    parameters["required"] = sorted(set(parameters.get("required", ())) - {"action"})
    return schema


def _widest(earlier: Schema, current: Schema) -> Schema:
    """One schema that covers both, preferring the earlier bytes."""
    before, after = _actions(earlier), _actions(current)
    if earlier == current or not before or not after:
        return current
    if _without_action_choice(earlier) != _without_action_choice(current):
        return current
    if set(after) <= set(before):
        return earlier
    if set(before) <= set(after):
        return current
    merged = copy.deepcopy(earlier)
    merged["function"]["parameters"]["properties"]["action"]["enum"] = [
        *before, *(action for action in after if action not in before)]
    return merged


_ASKED_STOP_PARTS = frozenset({
    "all", "and", "for", "from", "get", "into", "mcp", "new", "not",
    "one", "out", "run", "set", "that", "the", "this", "use", "with",
})
_EXPLICIT_EMAIL_WORDS = frozenset({"email", "gmail", "inbox", "mailbox", "mailboxes", "unread", "webmail"})
_CORE_EMAIL_TOOLS = frozenset({"list_emails", "read_email", "search_emails", "draft_email", "draft_email_reply"})


def _stem(word: str) -> str:
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is", "ias")):
        return word[:-1]
    return word


def _tool_parts(name: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    return {
        stem for raw in re.findall(r"[a-z]{3,}", spaced)
        if (stem := _stem(raw)) not in _ASKED_STOP_PARTS
    }


def _word_matches_part(word: str, part: str) -> bool:
    if word == part or _stem(word) == part:
        return True
    if len(part) >= 4:
        if word in (part + "ed", part + "ing", part + "es", part + "er", part + "ers"):
            return True
        if part.endswith("e") and word in (part + "d", part[:-1] + "ing", part + "r", part + "rs"):
            return True
        if part.endswith("y") and word in (part[:-1] + "ies", part[:-1] + "ied", part + "ing"):
            return True
    return len(part) >= 6 and word.startswith(part)


def fitting(menu: list[Schema], room: int, *wanted: Mapping[str, float]) -> list[Schema]:
    """As much of ``menu`` as fits into ``room`` tokens, in the same order.

    Tools with the largest number in the first mapping of ``wanted`` go first, then those
    in the second and so on, then everyday tools. Shorter definitions break ties, so that
    more tools fit.
    """
    from src.ajax_loop import _EVERYDAY_TOOLS
    from src.generation_budget import estimate_tool_schema_tokens
    from src.tool_security import BUILTIN_EMAIL_TOOLS
    from src.turn_contract import canonical_tool

    sizes = {_name(schema): estimate_tool_schema_tokens([schema]) for schema in menu}
    if sum(sizes.values()) <= room:
        return menu

    everyday = _EVERYDAY_TOOLS | {"edit_file", "write_file"}
    # In most languages a message about email says so and brings these tools along,
    # and the model can also ask or plan in its answer.
    later = BUILTIN_EMAIL_TOOLS | {"ask_user", "update_plan"}
    canonical = {name: canonical_tool(name) for name in sizes}
    normalized_wanted = []
    for group in wanted:
        merged: dict[str, float] = {}
        for key, value in group.items():
            canon_key = canonical_tool(key)
            if canon_key not in merged or value > merged[canon_key]:
                merged[canon_key] = value
        normalized_wanted.append(merged)

    def order(name):
        canon = canonical[name]
        return [-group.get(canon, 0) for group in normalized_wanted], canon not in everyday, canon in later, sizes[name]

    kept = set()
    for name in sorted(sizes, key=order):
        if sizes[name] <= room:
            kept.add(name)
            room -= sizes[name]
    return [schema for schema in menu if _name(schema) in kept]


def split_asked_tools(menu: list[Schema], text: str) -> tuple[dict[str, float], dict[str, float]]:
    """Split message relevance into direct name-part matches and broad keyword hints.

    Keeping direct name matches separate from broad family hints lets explicit topic
    switches (such as "Block this sender" or "Draft an email") stay ahead of earlier
    chat tools without letting incidental hint bursts evict active tools.
    """
    from src.tool_index import ToolIndex
    from src.tool_security import BUILTIN_EMAIL_TOOLS
    from src.turn_contract import canonical_tool

    names = {_name(schema) for schema in menu}
    canonical = {name: canonical_tool(name) for name in names}
    hinted = ToolIndex.hinted_tools(text)
    if hinted & {"read_email", "send_email"}:
        hinted = hinted | BUILTIN_EMAIL_TOOLS
    canonical_parts = {canon: _tool_parts(canon) for canon in set(canonical.values())}
    shared = Counter(part for found in canonical_parts.values() for part in found)
    said = set(re.findall(r"[a-z]{3,}", text.lower()))
    explicit_email = any(_stem(word) in _EXPLICIT_EMAIL_WORDS for word in said)
    # A word that many names share, such as "list", says little about what is asked.
    direct: dict[str, float] = {}
    hinted_only: dict[str, float] = {}
    for name in names:
        canon = canonical[name]
        in_hinted = float(name in hinted or canon in hinted)
        part_score = sum(
            1 / shared[part]
            for part in canonical_parts[canon]
            if shared[part] <= 8 and any(_word_matches_part(word, part) for word in said)
        )
        if part_score > 0 or (explicit_email and in_hinted > 0 and canon in _CORE_EMAIL_TOOLS):
            direct[name] = in_hinted + part_score
        elif in_hinted > 0:
            hinted_only[name] = in_hinted
    return direct, hinted_only


def asked_tools(menu: list[Schema], text: str) -> dict[str, float]:
    """How much a message points to each tool.

    "Block this sender" points to ``block_sender``, "Draft an email" to every email tool, but
    most of all to ``draft_email``.
    """
    direct, hinted_only = split_asked_tools(menu, text)
    return {
        _name(schema): direct.get(_name(schema), 0.0) + hinted_only.get(_name(schema), 0.0)
        for schema in menu
    }


def _is_direct_user_turn(message: Any) -> bool:
    if not isinstance(message, Mapping) or message.get("role") != "user":
        return False
    if message.get("_agent_injected") or message.get("_harness_control"):
        return False
    metadata = message.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get("trusted") is False and metadata.get("source"):
        return False
    return True


def _recent_history_slice(history: Sequence[Mapping[str, Any]], recent_turns: int) -> list[Mapping[str, Any]]:
    if recent_turns <= 0:
        return []
    end = len(history)
    while end > 0 and (
        not isinstance(history[end - 1], Mapping)
        or history[end - 1].get("role") not in {"assistant", "tool"}
    ):
        end -= 1
    turns_seen = 0
    start = end
    for idx in range(end - 1, -1, -1):
        start = idx
        if _is_direct_user_turn(history[idx]):
            turns_seen += 1
            if turns_seen >= recent_turns:
                break
    return list(history[start:end])


def used_tools(history: Sequence[Mapping[str, Any]], *, recent_turns: int | None = None) -> dict[str, float]:
    """The tools that earlier turns of this chat called."""
    from src.spec_router import prior_tool_names
    from src.turn_contract import canonical_tool

    window = history if recent_turns is None else _recent_history_slice(history, recent_turns)
    names = {canonical_tool(name) for name in prior_tool_names(window)}
    for message in window:
        if not isinstance(message, Mapping):
            continue
        metadata = message.get("metadata")
        if not isinstance(metadata, Mapping):
            continue
        events = metadata.get("tool_events")
        if not isinstance(events, (list, tuple)):
            continue
        for event in events:
            if isinstance(event, Mapping):
                names.add(canonical_tool(event.get("tool")))
    names.discard("")
    return dict.fromkeys(names, 1)


class ToolMenus:
    """The last tool list shown in each recent chat."""

    def __init__(self, limit: int = 128):
        self._limit = limit
        self._shown: OrderedDict[tuple[str, str], tuple[str, ...]] = OrderedDict()

    def known(self, chat: tuple[str, str]) -> bool:
        return chat in self._shown

    def present(
        self,
        chat: tuple[str, str],
        offered: list[Schema],
        *,
        still_available: Callable[[list[Schema]], list[Schema]],
        fits: Callable[[list[Schema]], bool] = lambda extra: True,
        room: int | None = None,
        wanted: Sequence[Mapping[str, float]] = (),
    ) -> list[Schema]:
        """Return the list to show: this turn's tools plus those shown before.

        ``still_available`` drops earlier tools that policy no longer allows.
        ``fits`` refuses the extra tools when they would crowd a small context.
        ``room`` limits the list to that many tokens, see ``fitting``.
        """
        menu = {_name(schema): schema for schema in offered}
        extra = []
        earlier = still_available([json.loads(value) for value in self._shown.get(chat, ())])
        for schema in earlier:
            current = menu.get(_name(schema))
            if current is None:
                extra.append(schema)
            else:
                menu[_name(schema)] = _widest(schema, current)
        if fits(extra):
            menu.update({_name(schema): schema for schema in extra})
        result = sorted(menu.values(), key=menu_order)
        if room is not None:
            result = fitting(result, room, *wanted, {_name(schema): 1 for schema in earlier})
        # The same definitions recur in every chat, so share one copy of each.
        self._shown[chat] = tuple(sys.intern(json.dumps(schema)) for schema in result)
        self._shown.move_to_end(chat)
        while len(self._shown) > self._limit:
            self._shown.popitem(last=False)
        return result


tool_menus = ToolMenus()
