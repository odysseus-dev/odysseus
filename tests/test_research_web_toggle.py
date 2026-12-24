"""With web access off the agent must not start research either (#5527)."""

from pathlib import Path

from src.tool_policy import (
    WEB_TOOL_NAMES,
    build_effective_tool_policy,
    tools_denied_without_web,
)

_CHAT_ROUTES = Path(__file__).resolve().parent.parent / "routes" / "chat_routes.py"


def test_agent_cannot_start_research_when_web_is_denied():
    denied = tools_denied_without_web(research_requested=False)
    assert "trigger_research" in denied
    assert WEB_TOOL_NAMES <= denied


def test_explicit_deep_research_request_still_runs_with_web_denied():
    assert "trigger_research" not in tools_denied_without_web(research_requested=True)


def test_reading_saved_research_is_never_denied():
    for requested in (True, False):
        assert "manage_research" not in tools_denied_without_web(research_requested=requested)


def test_denied_names_reach_the_gate_the_research_path_reads():
    policy = build_effective_tool_policy(
        disabled_tools=tools_denied_without_web(research_requested=False),
        last_user_message="search online for beans",
    )
    assert policy.blocks("trigger_research")
    assert not policy.blocks("manage_research")


def test_chat_route_applies_the_rule_on_the_web_denied_branch():
    source = _CHAT_ROUTES.read_text(encoding="utf-8")
    assert "tools_denied_without_web(research_requested=do_research)" in source
