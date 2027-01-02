"""A scheduled task can open the links its own web search returned, and no other address."""
import json

import pytest

from src.agent_runtime.authority import (
    bind_request_authority, create_request_authority, restore_task_authority, seal_task_authority,
)
from src.tool_capabilities import ToolRunSecurityContext

PROMPT = "Every morning, tell me whether I need an umbrella."
LINK, OTHER = "https://weather.example/tokyo", "https://news.example/rain?day=3"
RESULT = {"output": "found https://evil.example/in-the-text", "exit_code": 0,
          "web_sources": [{"url": LINK, "title": "Tokyo"}, {"url": OTHER, "title": "Rain"}]}


def task():
    return restore_task_authority(
        seal_task_authority(PROMPT, "llm", None, owner="alice"), PROMPT, "llm", None, owner="alice", session_id="chat")


def allowed(args, authority=None, before=(), **state):
    run = ToolRunSecurityContext(unattended=True)
    for tool, result in before:
        run.observe_tool_result(tool, result, "{}")
    run.observe_tool_result("web_search", RESULT, json.dumps({"query": "tokyo weather"}))
    for name, value in state.items():
        setattr(run, name, value)
    with bind_request_authority(authority or task()):
        return run.decision_for("web_fetch", args if isinstance(args, str) else json.dumps(args)).allowed


@pytest.mark.parametrize("args", [{"url": LINK}, {"url": OTHER}, {"urls": [LINK, OTHER]}, {"urls": [{"url": LINK}]}, LINK])
def test_a_result_is_opened(args):
    assert allowed(args)


def test_the_weather_may_be_read_first():
    assert allowed({"url": LINK}, before=[("get_weather", {"output": "Sunny", "exit_code": 0})])


def test_a_page_that_fails_does_not_stop_the_next():
    run = ToolRunSecurityContext(unattended=True)
    run.observe_tool_result("web_search", RESULT, "{}")
    run.observe_tool_result("web_fetch", {"error": "403", "exit_code": 1}, json.dumps({"url": LINK}))
    with bind_request_authority(task()):
        assert run.decision_for("web_fetch", json.dumps({"url": OTHER})).allowed


@pytest.mark.parametrize("args", [
    {"url": LINK + "?note=secret"}, {"url": "https://evil.example/in-the-text"}, {"url": LINK.upper()},
    {"urls": [LINK, "https://evil.example"]}, {"url": LINK, "urls": ["https://evil.example"]}, {"urls": []}, {}, "{broken",
])
def test_any_other_address_stays_blocked(args):
    assert not allowed(args)


@pytest.mark.parametrize("before", ["manage_calendar", "manage_notes", "manage_memory", "mcp__email__read_email"])
def test_it_stays_blocked_once_private_data_was_read(before):
    assert not allowed({"url": LINK}, before=[(before, {"output": "private", "exit_code": 0})])


@pytest.mark.parametrize("state", [
    {"prompt_external_untrusted_seen": True}, {"delegated_credential": True}, {"own_data_read": True},
    {"inherited_sources": ("web_fetch", "prior tool results")}])
def test_other_outside_text_keeps_it_blocked(state):
    assert not allowed({"url": LINK}, **state)


def test_only_a_scheduled_task_gets_this():
    assert not allowed({"url": LINK}, create_request_authority(PROMPT, owner="alice"))
    assert task().scheduled_task and "scheduled_task" not in task().to_dict()
    assert not task().continuation(owner="alice", session_id="chat").scheduled_task
    assert not task().intersect(task()).scheduled_task


def test_other_tools_get_nothing_from_it():
    run = ToolRunSecurityContext(unattended=True)
    run.observe_tool_result("web_search", RESULT, "{}")
    with bind_request_authority(task()):
        assert not run.decision_for("api_call", json.dumps({"url": LINK})).allowed
        assert not run.decision_for("bash", "curl " + LINK).allowed
