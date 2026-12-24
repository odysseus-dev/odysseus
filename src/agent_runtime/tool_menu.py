"""Keep the tool list a model sees steady across the turns of one chat.

Permissions are worked out from each request, so the tools and actions it may use
differ slightly from turn to turn. Chat templates put the tool list first, so any
difference made the model server process the whole conversation again.

A tool shown earlier in the chat therefore stays listed. Listing is not permission:
each call is still checked against what this request may use, and tools removed by
policy, account or connection disappear at once.

New chats share the start of the list too: tools that every request gets come first,
those whose presence or actions depend on the request come last.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
import copy
import json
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
    ) -> list[Schema]:
        """Return the list to show: this turn's tools plus those shown before.

        ``still_available`` drops earlier tools that policy no longer allows.
        ``fits`` refuses the extra tools when they would crowd a small context.
        """
        menu = {_name(schema): schema for schema in offered}
        extra = []
        for schema in still_available([json.loads(value) for value in self._shown.get(chat, ())]):
            current = menu.get(_name(schema))
            if current is None:
                extra.append(schema)
            else:
                menu[_name(schema)] = _widest(schema, current)
        if fits(extra):
            menu.update({_name(schema): schema for schema in extra})
        result = sorted(menu.values(), key=menu_order)
        # The same definitions recur in every chat, so share one copy of each.
        self._shown[chat] = tuple(sys.intern(json.dumps(schema)) for schema in result)
        self._shown.move_to_end(chat)
        while len(self._shown) > self._limit:
            self._shown.popitem(last=False)
        return result


tool_menus = ToolMenus()
