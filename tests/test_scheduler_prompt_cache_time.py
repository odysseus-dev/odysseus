"""Regression tests for #4850 — scheduled-task system prompt must not embed
a minute-level timestamp that busts the Anthropic prompt cache.

Three focused tests:
1. End-to-end: system prompt is clean; message ordering is [system, datetime
   user-context, task user-prompt] through the real _run_agent_loop.
2. Failure: agent errors propagate without an ungated fallback call.
3. Helper: current_datetime_context_message_for_tz() renders the correct local
   time for an explicit IANA timezone, and falls back to UTC for None or invalid.
"""

from __future__ import annotations

import json
import pytest
from datetime import datetime, timezone
from types import SimpleNamespace


def _make_task(prompt="run the digest"):
    return SimpleNamespace(
        crew_member_id=None, endpoint_url="http://ep/v1", model="m",
        session_id="s", owner="admin", prompt=prompt,
        name="job", max_steps=5, character_id=None,
    )


def _patch_scheduler_deps(monkeypatch):
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: [] if key == "disabled_tools" else default,
    )
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    monkeypatch.setattr("src.endpoint_resolver.resolve_owner_registered_endpoint",
                        lambda *a, **k: SimpleNamespace(base_url="http://ep/v1"))
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint_runtime",
                        lambda ep, owner=None: (ep.base_url, None))


# ---------------------------------------------------------------------------
# Test 1 — end-to-end: system is clean; agent-loop message ordering is correct
# ---------------------------------------------------------------------------

async def test_scheduler_agent_loop_path(monkeypatch):
    """Drive _execute_llm_task end-to-end (real _run_agent_loop, stubbed
    stream_agent_loop).  Asserts:
      - system message contains no 'Current time:' prefix
      - messages[1] is a user-role date/time context block
      - messages[2] is the task prompt
    """
    _patch_scheduler_deps(monkeypatch)

    captured = {}

    async def _stub_stream(**kwargs):
        captured["messages"] = list(kwargs.get("messages", []))
        return
        yield  # async generator

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", _stub_stream)
    monkeypatch.setattr("src.task_endpoint.resolve_task_candidates", lambda **kw: [])

    from src.task_scheduler import TaskScheduler
    await TaskScheduler(session_manager=None)._execute_llm_task(_make_task(), db=None)

    msgs = captured.get("messages", [])
    assert len(msgs) == 3, f"expected 3 messages, got {len(msgs)}"
    assert msgs[0]["role"] == "system"
    assert "Current time:" not in msgs[0]["content"]
    assert msgs[1]["role"] == "user"
    assert "## Current date and time" in msgs[1]["content"]
    assert msgs[2]["role"] == "user"
    assert msgs[2]["content"] == "run the digest"


async def test_scheduler_retires_unattended_exact_approval(monkeypatch):
    _patch_scheduler_deps(monkeypatch)
    from src.task_scheduler import TaskScheduler
    from src.tool_approvals import tool_approval_store
    from src.tool_capabilities import capabilities_for_action

    pending = tool_approval_store.create(
        owner="admin",
        session_id="s",
        origin_run_id="scheduled-run",
        tool_name="bash",
        content="printf exact",
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", "printf exact"),
    )
    approval = pending.public_payload()

    async def fake_stream_agent_loop(*args, **kwargs):
        yield "data: " + json.dumps({
            "type": "tool_output",
            "tool": "bash",
            "output": "Waiting for an exact user approval.",
            "ask_user": approval,
        }) + "\n\n"

    monkeypatch.setattr(
        "src.agent_runtime.canonical_adapter.stream_application_turn",
        fake_stream_agent_loop,
    )
    monkeypatch.setattr(
        "src.task_endpoint.resolve_task_candidates",
        lambda **kwargs: [],
    )
    result = await TaskScheduler(session_manager=None)._run_agent_loop(
        "http://ep/v1",
        "model",
        _make_task(),
        "s",
    )

    assert "paused safely" in result
    assert "That action was not executed" in result
    assert tool_approval_store.peek(pending.approval_id) is None


# ---------------------------------------------------------------------------
# Test 2: execution failures cannot fall back to an ungated success.
# ---------------------------------------------------------------------------

async def test_scheduler_execution_error_has_no_simple_fallback(monkeypatch):
    _patch_scheduler_deps(monkeypatch)
    from unittest.mock import AsyncMock
    from src.task_scheduler import TaskScheduler

    async def fail(*args, **kwargs):
        raise RuntimeError("simulated failure")

    fallback = AsyncMock(return_value="fallback success claim")
    monkeypatch.setattr("src.task_endpoint.task_llm_call_async", fallback)
    scheduler = TaskScheduler(session_manager=None)
    scheduler._run_agent_loop = fail
    with pytest.raises(RuntimeError, match="simulated failure"):
        await scheduler._execute_llm_task(_make_task(prompt="send the digest"), db=None)
    fallback.assert_not_awaited()



# ---------------------------------------------------------------------------
# Test 3 — current_datetime_context_message_for_tz() timezone resolution
# ---------------------------------------------------------------------------

def test_datetime_context_message_for_tz(monkeypatch):
    """Three cases with a fixed UTC timestamp (2026-06-25 18:00 UTC):
      - explicit 'America/New_York' → 2:00 PM EDT, UTC-04:00
      - None                        → UTC fallback: 6:00 PM, UTC+00:00
      - invalid IANA name           → UTC fallback: same
    """
    from src.user_time import current_datetime_context_message_for_tz

    fixed = datetime(2026, 6, 25, 18, 0, tzinfo=timezone.utc)

    # Explicit IANA timezone
    msg = current_datetime_context_message_for_tz("America/New_York", fixed)
    assert msg["role"] == "user"
    assert "America/New_York" in msg["content"]
    assert "UTC-04:00" in msg["content"]
    assert "2:00 PM" in msg["content"]

    # None → UTC (preserves old scheduler behaviour for tasks without a crew tz)
    msg = current_datetime_context_message_for_tz(None, fixed)
    assert "UTC+00:00" in msg["content"]
    assert "6:00 PM" in msg["content"]

    # Invalid IANA name → UTC fallback, no exception raised
    msg = current_datetime_context_message_for_tz("Not/A_Real_Zone", fixed)
    assert "UTC+00:00" in msg["content"]
    assert "6:00 PM" in msg["content"]
