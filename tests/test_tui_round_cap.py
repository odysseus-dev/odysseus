"""TUI agent turns use short lookup limits and adaptive coding turns."""

import json

from src.tool_policy import WEB_TOOL_NAMES
from routes.chat_routes import (
    _effective_agent_rounds,
    _effective_native_output_tokens,
    _parse_client_runtime_context,
)
from src.agent_loop import _looks_like_workspace_coding_request
from src.tool_types import ToolBlock




def test_tui_non_coding_turn_caps_stale_persisted_setting():
    assert _effective_agent_rounds(100, {"surface": "odysseus-tui"}, 20) == 20
    assert _effective_agent_rounds("bad", {"surface": "odysseus-tui"}, 20) == 20


def test_tui_coding_turn_uses_adaptive_stopping():
    prompt = (
        "Inspect this local repository, repair the parser, and run the focused tests."
    )
    assert _effective_agent_rounds(
        100,
        {"surface": "odysseus-tui"},
        20,
        message=prompt,
    ) is None


def test_tui_read_only_turn_keeps_short_round_cap():
    assert _effective_agent_rounds(
        100,
        {"surface": "odysseus-tui"},
        20,
        message="Inspect this local repository and report its top-level files.",
    ) == 20




def test_webui_non_workspace_turn_keeps_configured_round_limit():
    assert _effective_agent_rounds(100, {"surface": "webui"}, 20) == 100


def test_unattended_native_terminal_agent_honors_explicit_round_budget():
    assert _effective_agent_rounds(
        6,
        {
            "surface": "odysseus-native",
            "terminal_agent": True,
            "unattended_mode": True,
            "max_agent_rounds": 30,
        },
        20,
    ) == 30


def test_unattended_native_terminal_agent_without_budget_is_finite():
    assert _effective_agent_rounds(
        6,
        {
            "surface": "odysseus-native",
            "terminal_agent": True,
            "unattended_mode": True,
        },
        20,
    ) == 6


def test_attended_native_terminal_agent_keeps_configured_round_limit():
    assert _effective_agent_rounds(
        6,
        {
            "surface": "odysseus-native",
            "terminal_agent": True,
            "unattended_mode": False,
        },
        20,
    ) == 6


def test_unattended_native_runtime_can_bound_output_without_changing_ui_preset():
    native = {
        "surface": "odysseus-native",
        "terminal_agent": True,
        "unattended_mode": True,
        "max_output_tokens": 8192,
    }

    assert _effective_native_output_tokens(32768, native) == 8192
    assert _effective_native_output_tokens(
        32768, {"surface": "webui", "max_output_tokens": 512}
    ) == 32768
    assert _effective_native_output_tokens(
        32768, {**native, "max_output_tokens": "bad"}
    ) == 32768
    assert _effective_native_output_tokens(
        32768, {**native, "max_output_tokens": 1}
    ) == 256


def test_native_runtime_context_preserves_only_a_bounded_output_cap():
    context = _parse_client_runtime_context({
        "surface": "odysseus-native",
        "terminal_agent": True,
        "unattended_mode": True,
        "max_output_tokens": 8192,
    })
    assert context["max_output_tokens"] == 8192
    assert _parse_client_runtime_context({
        "surface": "odysseus-tui",
        "terminal_agent": True,
        "unattended_mode": True,
        "max_output_tokens": 8192,
    }).get("max_output_tokens") is None


def test_webui_workspace_coding_turn_uses_adaptive_stopping():
    assert _effective_agent_rounds(
        20,
        {"surface": "webui"},
        20,
        message="Repair the parser and verify the change.",
        workspace_agent_intent=True,
    ) is None























































def test_filename_edit_in_explicit_workspace_is_coding_request():
    assert _looks_like_workspace_coding_request(
        'Edit fixture.py in the active workspace: change VALUE from "before" to "after".'
    )


















































def _host_bridge_context():
    return {
        "surface": "odysseus-tui",
        "session_cwd": "/home/tester/project",
        "host_shell_bridge": {"url": "http://host.docker.internal:17654/run"},
        "runtime_execution_contract": {
            "local_workspace_tasks": "use_host_shell_bridge",
        },
    }






















