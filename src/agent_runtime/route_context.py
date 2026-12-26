"""The route currently answering an agent request.

A request can be answered by its primary candidate or, after a provider failure,
by a fallback. Three events change which route the loop is on:

* building the request for a candidate (records the request messages and the
  context window that route's metrics are measured against);
* a ``fallback`` event naming the candidate that actually answered
  (:meth:`RouteContext.adopt_route`);
* a textual-tool recovery for the primary candidate after the provider rejects
  native tool schemas (:meth:`RouteContext.adopt_textual_recovery`).

``stream_agent_loop`` used to keep this as loose locals mutated through
``nonlocal`` from two closures, with the list of fields to copy from a route
state written out separately at each adoption site. This object owns those
fields and makes each transition one method.

Deliberately not here: ``messages`` and ``_relevant_tools``. Both are shared,
rebound and mutated in place across the whole turn (hundreds of sites, and
captured by tool-dispatch closures), so the adoption sites still assign them
next to the transition. Tool security state (``disabled_tools``,
``tool_policy``, the run's security context) is also left with its owner; a
route change adjusts those only under the existing Qwen router rule in the
coordinator.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Optional


@dataclass(frozen=True)
class FallbackToolPolicyTransition:
    """Policy changes requested by a route fallback, applied by the coordinator."""

    disabled_tool_names_to_remove: frozenset[str]
    tool_policy: Any


def fallback_tool_policy_transition(
    state: dict,
    tool_policy: Any,
    *,
    email_tool_policy_names,
) -> FallbackToolPolicyTransition:
    """Plan the existing Qwen fallback tool-policy adjustment without mutating state.

    The coordinator still owns and mutates its request-local disabled-tool set.
    This function owns only which names the fallback route may re-enable and
    the corresponding immutable ``ToolPolicy`` replacement.
    """
    if state["ody_notes_finetune_mode"]:
        return FallbackToolPolicyTransition(
            disabled_tool_names_to_remove=frozenset({
                "manage_notes", "manage_calendar", "manage_tasks",
            }),
            tool_policy=tool_policy,
        )

    relevant_tools = state["relevant_tools"]
    if not state["qwen38_tool_router"] or relevant_tools is None:
        return FallbackToolPolicyTransition(frozenset(), tool_policy)

    allowed_names = set()
    for tool in relevant_tools:
        allowed_names.update(email_tool_policy_names(tool))
    if tool_policy and not tool_policy.block_all_tool_calls:
        tool_policy = replace(
            tool_policy,
            disabled_tools=frozenset(
                set(tool_policy.disabled_tools) - allowed_names
            ),
            hidden_tools=frozenset(
                set(tool_policy.hidden_tools) - allowed_names
            ),
        )
    return FallbackToolPolicyTransition(
        disabled_tool_names_to_remove=frozenset(allowed_names),
        tool_policy=tool_policy,
    )


@dataclass
class RouteContext:
    """Mutable on purpose: closures hold one instance and observe every transition."""

    # State the run started on, and the per-round state derived from it.
    primary_state: dict
    state: dict = field(default_factory=dict)
    # Route state by candidate index for the round in progress.
    candidate_states: dict = field(default_factory=dict)
    # Fields adopted from whichever route is answering.
    mcp_schemas: Any = None
    is_api_model: bool = False
    is_ollama_native: bool = False
    ollama_openai_compat: bool = False
    # What the most recently built request was measured against.
    last_request_messages: Optional[list] = None
    last_context_length: int = 0

    @classmethod
    def start(cls, primary_state: dict) -> "RouteContext":
        """Begin on the primary candidate's route."""
        route = cls(primary_state=primary_state)
        route.adopt_route(primary_state)
        return route

    def adopt_route(self, state: dict) -> None:
        """Take the answering route's schemas and transport flags from ``state``."""
        self.mcp_schemas = state["mcp_schemas"]
        self.is_api_model = state["is_api_model"]
        self.is_ollama_native = state["is_ollama_native"]
        self.ollama_openai_compat = state["ollama_openai_compat"]

    def begin_round(self, state: dict) -> None:
        """Install the round's route state. Candidate states restart separately."""
        self.state = state

    def reset_candidates(self) -> None:
        """Candidate 0 is the route the round was just set up on."""
        self.candidate_states = {0: self.state}

    def record_request(self, request_messages: list, context_length: int) -> None:
        """Remember the request just built and the window it is measured against."""
        self.last_request_messages = request_messages
        self.last_context_length = context_length

    def adopt_textual_recovery(self, state: dict) -> None:
        """Make a textual-tool state the primary route.

        After native schemas are rejected the route is, by definition, neither an
        API nor an Ollama native transport, whatever the rebuilt state says.
        """
        self.primary_state = state
        self.state = state
        self.mcp_schemas = state["mcp_schemas"]
        self.is_api_model = False
        self.is_ollama_native = False
        self.ollama_openai_compat = False
