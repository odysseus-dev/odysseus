"""Adversarial linear-time regression tests for polynomial ReDoS remediations."""

import time

import pytest

from backend.agent import compact_responses, compact_tool_guards
from routes import calendar_routes, chat_helpers as route_chat_helpers, chat_routes
from services.memory import skill_format
from src import (
    agent_evidence,
    browser_observation,
    chat_helpers,
    tool_parsing,
    tool_result_summaries,
    tool_routing_experiment,
    turn_contract,
)


def _assert_fast(fn, *args, limit_s: float = 0.5, **kwargs):
    # These synchronous parser checks measure CPU work independently of runner scheduling.
    start = time.thread_time()
    res = fn(*args, **kwargs)
    elapsed = time.thread_time() - start
    assert elapsed < limit_s, f"{fn.__name__} used {elapsed:.3f}s CPU (limit {limit_s}s)"
    return res


def test_chat_helpers_extract_urls_alerts_1217_1218():
    # Valid URL punctuation preservation and unbalanced paren stripping
    assert chat_helpers.extract_urls("See (https://en.wikipedia.org/wiki/Python_(programming_language)).") == [
        "https://en.wikipedia.org/wiki/Python_(programming_language)"
    ]
    assert chat_helpers.extract_urls("Visit https://example.com/a?x=1!!!") == [
        "https://example.com/a?x=1"
    ]
    # Adversarial payload for GitHub Code Scanning Alerts #1217 and #1218
    flood = "https://example.com/" + "!" * 50_000 + "a"
    res = _assert_fast(chat_helpers.extract_urls, flood)
    assert res == [flood]
    paren_flood = "https://example.com/" + "!" * 50_000 + "))"
    res2 = _assert_fast(chat_helpers.extract_urls, paren_flood)
    assert res2 == ["https://example.com/"]


def test_calendar_routes_parsers_are_linear():
    assert calendar_routes.parse_due_for_user("tomorrow 5pm")
    assert calendar_routes._parse_dt("next monday at 9:30 am") is not None
    with pytest.raises(ValueError):
        _assert_fast(calendar_routes.parse_due_for_user, "tmrw" + "\t" * 40_000 + "X")
    with pytest.raises(ValueError):
        _assert_fast(calendar_routes._parse_dt, "next\t0" + "\t" * 40_000 + "X")
    with pytest.raises(ValueError):
        _assert_fast(calendar_routes._parse_dt, "\t" * 40_000 + "X")


def test_skill_format_parsers_are_linear():
    fm, body = skill_format.parse_frontmatter("---\nname: demo\ntags:\n  - a\n  - b\n---\n## Procedure\n- step one\n")
    assert fm["name"] == "demo" and fm["tags"] == ["a", "b"]
    sections = skill_format.parse_body(body)
    assert sections["procedure"] == ["step one"]

    _assert_fast(skill_format.parse_frontmatter, "---\n_:" + "\t" * 40_000 + "\n-" + "\t" * 40_000 + "\n---\n")
    _assert_fast(skill_format.parse_body, "##\t" + "\t" * 40_000 + "\n*\t" + "\t" * 40_000)


def test_route_chat_helpers_and_chat_routes_matchers_are_linear():
    _assert_fast(route_chat_helpers.clean_repeated_assistant_content, "\t" * 40_000 + "ok")
    _assert_fast(route_chat_helpers._normalize_thinking, "a" + "\n\n" * 20_000 + "x")
    assert chat_routes._WEB_FOLLOWUP_RE.fullmatch("What else did it say about pricing?")
    _assert_fast(chat_routes._WEB_FOLLOWUP_RE.search, "yes" + "\t\t\t" * 20_000 + "X")


def test_tool_routing_experiment_web_reference_is_linear():
    assert tool_routing_experiment.WEB_REFERENCE.search("Check example.com/docs") is not None
    assert tool_routing_experiment.WEB_REFERENCE.search("read notes.txt") is None
    assert _assert_fast(tool_routing_experiment.WEB_REFERENCE.search, "0." * 25_000 + "X") is None


def test_turn_contract_matchers_are_linear():
    assert turn_contract.inline_text_transformation("Please fix spelling: teh cat") is True
    assert turn_contract.result_reference_followup("show me the links please") is True
    _assert_fast(turn_contract.inline_text_transformation, "\t" * 40_000 + "X")
    _assert_fast(turn_contract.result_reference_followup, "\t" * 40_000 + "X")
    _assert_fast(turn_contract._routing_email_scope, "email " + "use\t " + "\t " * 20_000 + "X")
    _assert_fast(
        turn_contract.requested_capabilities,
        "the\ttask\tis\tto\t" + "\t\t" * 10_000 + "X",
        limit_s=1.0,
    )
    _assert_fast(
        turn_contract.corrected_browser_target,
        "-" * 40_000 + "X",
        [{"role": "user", "content": "browse wrong.example"}],
    )


def test_retained_compact_helpers_and_browser_observation_are_linear():
    # Harness V2 retired src.clean_agent_preview. These are the helpers it
    # kept from that module, with the same SEC remediations.
    _assert_fast(
        compact_responses.tasks_terminal_response,
        "1. " + "a (b) \u2014 " * 8_000 + "x",
    )
    _assert_fast(compact_responses.note_search_result_empty, "no " + " " * 40_000 + "notes found x")
    assert compact_responses.note_search_result_empty("  No notes   found. ") is True
    assert compact_responses.note_search_result_empty("No notes found here") is False
    guard = dict(canonical=lambda name: name, existing_message_tools=frozenset({"read_email"}),
                 successful_email_identifiers=lambda history: {"uid": set(), "message_id": set()})
    _assert_fast(compact_tool_guards.email_identifier_error, "read_email", {"uid": "<" * 40_000}, **guard)
    assert "placeholders" in compact_tool_guards.email_identifier_error("read_email", {"uid": "<uid>"}, **guard)
    assert "placeholders" not in compact_tool_guards.email_identifier_error("read_email", {"uid": "<a>b>"}, **guard)
    _assert_fast(
        browser_observation.compact_browser_observation,
        {"snapshot": "\t" * 40_000 + "generic"},
    )
    _assert_fast(
        agent_evidence._explicit_tool_paths,
        "apply_patch",
        "*** Update File:" + "\t" * 40_000 + "foo.py",
    )
    _assert_fast(
        tool_parsing.parse_tool_blocks,
        "args => " + "'" * 40_000,
    )


def test_tool_routing_turn_contract_and_agent_loop_leaf_parsers_are_linear():
    from src import tool_routing_experiment, turn_contract

    _assert_fast(tool_routing_experiment.WEB_REFERENCE.search, "0" * 40_000 + "!")
    assert tool_routing_experiment.WEB_REFERENCE.search("visit example.com/docs") is not None
    assert tool_routing_experiment.WEB_REFERENCE.search("read /tmp/foo.txt") is None
    assert tool_routing_experiment.WEB_REFERENCE.search("user@example.com") is None

    _assert_fast(turn_contract._clause_capabilities, "solve the task efficiently before timeout (" * 1_000)
    assert turn_contract._clause_capabilities("Please solve this task efficiently before the timeout (30s)") == set()

    _assert_fast(
        tool_result_summaries._memory_list_summary_from_tool_output,
        "Memory: 0 saved entrie (" * 3_000,
    )
    assert route_chat_helpers.clean_repeated_assistant_content("ls.\n\n</think>\n\nHere is the answer.") == "Here is the answer."
    _assert_fast(route_chat_helpers.clean_repeated_assistant_content, "a" + "\n" * 40_000 + "ok")
    # The legacy loop's preamble, note-title and media-extraction leaf parsers
    # were retired with that loop; no copy remains in the merged tree.
