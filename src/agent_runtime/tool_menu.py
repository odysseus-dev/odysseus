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


def fitting(menu: list[Schema], room: int, *wanted: Mapping[str, float]) -> list[Schema]:
    """As much of ``menu`` as fits into ``room`` tokens, in the same order.

    Tools with the largest number in the first mapping of ``wanted`` go first, then those
    in the second and so on, then everyday tools. Shorter definitions break ties, so that
    more tools fit.
    """
    from src.ajax_loop import _EVERYDAY_TOOLS
    from src.generation_budget import estimate_tool_schema_tokens
    from src.tool_security import BUILTIN_EMAIL_TOOLS

    sizes = {_name(schema): estimate_tool_schema_tokens([schema]) for schema in menu}
    if sum(sizes.values()) <= room:
        return menu

    everyday = _EVERYDAY_TOOLS | {"edit_file", "write_file"}
    # In most languages a message about email says so and brings these tools along,
    # and the model can also ask or plan in its answer.
    later = BUILTIN_EMAIL_TOOLS | {"ask_user", "update_plan"}

    def order(name):
        return [-group.get(name, 0) for group in wanted], name not in everyday, name in later, sizes[name]

    kept = set()
    for name in sorted(sizes, key=order):
        if sizes[name] <= room:
            kept.add(name)
            room -= sizes[name]
    return [schema for schema in menu if _name(schema) in kept]


def asked_tools(menu: list[Schema], text: str) -> dict[str, float]:
    """How much a message points to each tool.

    "Block this sender" points to ``block_sender``, "Draft an email" to every email tool, but
    most of all to ``draft_email``.
    """
    from src.tool_index import ToolIndex
    from src.tool_security import BUILTIN_EMAIL_TOOLS

    names = {_name(schema) for schema in menu}
    hinted = ToolIndex.hinted_tools(text)
    if hinted & {"read_email", "send_email"}:
        hinted = hinted | BUILTIN_EMAIL_TOOLS
    parts = {name: set(re.findall(r"[a-z]{3,}", name.rstrip("s"))) for name in names}
    shared = Counter(part for found in parts.values() for part in found)
    said = re.findall(r"[a-z]{3,}", text.lower())
    # A word that many names share, such as "list", says little about what is asked.
    return {name: (name in hinted) + sum(1 / shared[part] for part in parts[name] if shared[part] <= 8
                                         and any(word.startswith(part) for word in said))
            for name in names}


def used_tools(history: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    """The tools that earlier turns of this chat called."""
    from src.spec_router import prior_tool_names
    from src.turn_contract import canonical_tool

    return dict.fromkeys(prior_tool_names(history) | {
        canonical_tool(event.get("tool")) for message in history
        for event in (message.get("metadata") or {}).get("tool_events") or ()}, 1)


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
