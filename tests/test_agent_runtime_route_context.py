"""Route state transitions owned by RouteContext."""

from src.agent_runtime.route_context import RouteContext
from src.agent_runtime.route_context import fallback_tool_policy_transition
from src.tool_policy import ToolPolicy


def _state(**overrides):
    state = {
        "messages": ["m"],
        "mcp_schemas": ["schema"],
        "relevant_tools": {"t"},
        "is_api_model": True,
        "is_ollama_native": True,
        "ollama_openai_compat": True,
    }
    state.update(overrides)
    return state


def test_start_adopts_the_primary_routes_fields():
    primary = _state()

    route = RouteContext.start(primary)

    assert route.primary_state is primary
    assert route.mcp_schemas is primary["mcp_schemas"]
    assert (route.is_api_model, route.is_ollama_native, route.ollama_openai_compat) == (
        True, True, True,
    )
    assert route.last_request_messages is None
    assert route.last_context_length == 0


def test_adopt_route_replaces_flags_and_schemas_but_not_the_primary_state():
    primary = _state()
    route = RouteContext.start(primary)
    answering = _state(
        mcp_schemas=["other"], is_api_model=False,
        is_ollama_native=False, ollama_openai_compat=False,
    )

    route.adopt_route(answering)

    assert route.primary_state is primary
    assert route.mcp_schemas == ["other"]
    assert (route.is_api_model, route.is_ollama_native, route.ollama_openai_compat) == (
        False, False, False,
    )


def test_begin_round_installs_the_state_without_touching_adopted_fields():
    route = RouteContext.start(_state())
    round_state = {"messages": ["x"]}

    route.begin_round(round_state)

    assert route.state is round_state
    assert route.is_api_model is True


def test_candidate_zero_is_the_state_the_round_began_with():
    route = RouteContext.start(_state())
    round_state = {"messages": ["x"]}
    route.begin_round(round_state)
    route.reset_candidates()

    assert route.candidate_states == {0: round_state}
    assert route.candidate_states[0] is round_state


def test_candidate_states_restart_each_round_but_keep_identity_for_closures():
    route = RouteContext.start(_state())
    route.begin_round({"round": 1})
    route.reset_candidates()
    held = route.candidate_states
    held[1] = {"extra": True}

    route.begin_round({"round": 2})
    route.reset_candidates()

    assert route.candidate_states == {0: {"round": 2}}
    # A closure holding the route sees the new mapping through the route.
    assert route.candidate_states is not held


def test_record_request_keeps_the_latest_messages_and_window():
    route = RouteContext.start(_state())
    first, second = ["a"], ["b", "c"]

    route.record_request(first, 4096)
    route.record_request(second, 8192)

    assert route.last_request_messages is second
    assert route.last_context_length == 8192


def test_textual_recovery_makes_the_state_primary_and_clears_transport_flags():
    route = RouteContext.start(_state())
    route.begin_round({"round": 1})
    rebuilt = _state(mcp_schemas=["textual"], is_api_model=True, is_ollama_native=True)

    route.adopt_textual_recovery(rebuilt)

    assert route.primary_state is rebuilt
    assert route.state is rebuilt
    assert route.mcp_schemas == ["textual"]
    assert (route.is_api_model, route.is_ollama_native, route.ollama_openai_compat) == (
        False, False, False,
    )


def test_recovery_does_not_touch_the_recorded_request():
    route = RouteContext.start(_state())
    route.record_request(["kept"], 2048)

    route.adopt_textual_recovery(_state())

    assert route.last_request_messages == ["kept"]
    assert route.last_context_length == 2048


def test_two_closures_sharing_a_route_observe_each_others_transitions():
    route = RouteContext.start(_state())

    def build(messages, window):
        route.record_request(messages, window)

    def read():
        return route.last_request_messages, route.last_context_length

    build(["x"], 123)

    assert read() == (["x"], 123)


def test_notes_fallback_reenables_only_its_existing_tool_family():
    transition = fallback_tool_policy_transition(
        {"ody_notes_finetune_mode": True, "qwen38_tool_router": True,
         "relevant_tools": {"email"}},
        ToolPolicy(disabled_tools=frozenset({"manage_notes", "bash"})),
        email_tool_policy_names=lambda _: {"send_email"},
    )

    assert transition.disabled_tool_names_to_remove == frozenset({
        "manage_notes", "manage_calendar", "manage_tasks",
    })
    assert transition.tool_policy.disabled_tools == frozenset({"manage_notes", "bash"})


def test_qwen_fallback_policy_transition_preserves_unrelated_and_block_all_rules():
    state = {
        "ody_notes_finetune_mode": False,
        "qwen38_tool_router": True,
        "relevant_tools": {"list_emails", "read_email"},
    }
    policy = ToolPolicy(
        disabled_tools=frozenset({"mcp__email__list_emails", "bash"}),
        hidden_tools=frozenset({"read_email", "web_search"}),
    )

    transition = fallback_tool_policy_transition(
        state,
        policy,
        email_tool_policy_names=lambda name: {
            "mcp__email__list_emails", "read_email",
        } if name in {"list_emails", "read_email"} else set(),
    )

    assert transition.disabled_tool_names_to_remove == frozenset({
        "mcp__email__list_emails", "read_email",
    })
    assert transition.tool_policy.disabled_tools == frozenset({"bash"})
    assert transition.tool_policy.hidden_tools == frozenset({"web_search"})

    blocked = ToolPolicy(block_all_tool_calls=True, disabled_tools=frozenset({"bash"}))
    blocked_transition = fallback_tool_policy_transition(
        state,
        blocked,
        email_tool_policy_names=lambda _: {"list_emails"},
    )
    assert blocked_transition.disabled_tool_names_to_remove == frozenset({"list_emails"})
    assert blocked_transition.tool_policy is blocked
