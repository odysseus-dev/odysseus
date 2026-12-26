"""Tool-schema exclusions applied to what a route offers the model.

Offering a schema is not authority. This filter only decides which schemas the
model can see; execution is still gated by the loop and the dispatcher, and
only a one-use server record can cross the approval boundary. Candidate actions
stay visible after taint so the model can propose the exact call that the
server then seals for user approval.

The filter used to be a closure in `stream_agent_loop` over four enclosing
names. They are explicit arguments now; nothing here reads loop state.
"""
from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any


def _schema_name(schema: Mapping[str, Any]) -> Any:
    return schema.get("function", {}).get("name", schema.get("name"))


def filter_route_tool_schemas(
    schemas: Iterable[Mapping[str, Any]] | None,
    *,
    hard_denials: Collection[str],
    tool_policy: Any,
    delegated_credential: bool,
    delegated_tool_is_blocked: Callable[[Any], bool],
) -> list[Mapping[str, Any]]:
    """Drop caller-denied tools, everything under a block-all policy, and the
    tools a delegated credential may not use. Order is preserved."""
    return [
        schema for schema in schemas or ()
        if _schema_name(schema) not in hard_denials
        and not (tool_policy and tool_policy.block_all_tool_calls)
        and not (delegated_credential and delegated_tool_is_blocked(_schema_name(schema)))
    ]
