"""What the gate knows about a conversation does not depend on what still fits into the request.

These run the engine itself with an inert model.
"""
import pytest

from src.agent_runtime.canonical_history import gate_timeline, validate_raw_history
from src.tool_capabilities import ToolRunSecurityContext
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import candidate, frames, request, run, script  # noqa: F401

FILLER = "word " * 900


@pytest.fixture(autouse=True)
def _external_context_gate_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _outside(name="web_fetch"):
    return {"trusted": False, "tool_gate_untrusted": True, "source": f"tool result: {name}"}


def _result(name, text="result"):
    """A stored result. Two results of one tool have equal metadata."""
    return {"role": "user", "content": f"{name}: {text}", "metadata": _outside(name)}


def _chat(*order, filler=FILLER):
    messages = []
    for name in order:
        messages += [{"role": "user", "content": f"please {filler}"}, _result(name),
                     {"role": "assistant", "content": f"done {filler}"}]
    return [*messages, {"role": "user", "content": "And now?"}]


@pytest.fixture
def gates(monkeypatch):
    """Every gate that the engine creates."""
    seen = []
    original = ToolRunSecurityContext.observe_messages

    def observe(self, messages):
        if self not in seen:
            seen.append(self)
        return original(self, messages)

    monkeypatch.setattr(ToolRunSecurityContext, "observe_messages", observe)
    return seen


async def _run(monkeypatch, workspace, messages, context_length):
    sent = script(monkeypatch, [frames(answer="Answered.")])
    options = request(workspace, "main", context_length=context_length, max_tokens=256)
    options["messages"] = messages
    await run(options)
    return str(sent[0][0]["messages"])


@pytest.mark.parametrize("order,private_after_outside", [
    (("web_fetch", "manage_notes", "web_fetch"), True),
    (("web_fetch", "manage_notes", "web_fetch", "web_fetch"), True),
    (("manage_notes", "web_fetch", "web_fetch"), False),
    (("manage_notes", "manage_notes", "web_fetch"), False),
])
@pytest.mark.parametrize("context_length", [4096, 200_000])
async def test_trimming_neither_forgets_nor_invents_the_order(
        monkeypatch, security_admin, gates, order, private_after_outside, context_length):  # noqa: F811
    messages = _chat(*order)
    sent = await _run(monkeypatch, security_admin, messages, context_length)
    assert (f"{order[0]}: result" in sent) is (context_length > 100_000) or order.count(order[0]) > 1
    assert (sent.count("please word") == len(order)) is (context_length > 100_000)
    assert gates and any(gate.external_origin_seen for gate in gates)
    assert any(gate.private_read_after_outside for gate in gates) is private_after_outside

    # The next turn of the same chat decides the same.
    gates.clear()
    follow_up = [*messages, {"role": "assistant", "content": "Answered."}, {"role": "user", "content": "And then?"}]
    await _run(monkeypatch, security_admin, follow_up, context_length)
    assert any(gate.private_read_after_outside for gate in gates) is private_after_outside


def test_each_message_counts_once_and_in_its_place():
    messages = _chat("web_fetch", "manage_notes", "web_fetch", filler="")
    raw = validate_raw_history(messages)
    assert [m["content"] for m in gate_timeline(raw, messages)] == [m["content"] for m in messages]


def test_a_marker_that_only_the_request_carries_still_counts():
    stored = [{"role": "user", "content": "page"}, {"role": "user", "content": "And now?"}]
    sent = [{**stored[0], "metadata": _outside()}, stored[1]]
    gate = ToolRunSecurityContext()
    gate.observe_messages(gate_timeline(stored, sent))
    assert gate.external_origin_seen


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("window", ["route", "engine", "group_limit", "evicted", "reverse"])
async def test_retained_read_keeps_its_dependency(
        monkeypatch, security_admin, gates, entry, window):  # noqa: F811
    from core.models import ChatMessage, Session
    from src.agent_runtime.authority import create_request_authority
    from src.tool_history import project_tool_history
    from tests.test_tool_history_gate_scope import _event

    history = []
    for i, tool in enumerate(("web_fetch", "manage_notes", "web_fetch")):
        if window == "reverse" and i == 0:
            continue
        question = "read " + ("word " * 5300 if window == "engine" and i == 0 else "")
        history.extend([ChatMessage("user", question), ChatMessage("assistant", "answer", metadata={
            "tool_events": [_event(tool, {"content": "result"}, i)]})])
        if (window == "group_limit" and i == 0) or (window == "evicted" and i == 2):
            for _ in range(9):
                history.extend([ChatMessage("user", "hello"), ChatMessage("assistant", "hi")])
    history.append(ChatMessage("user", "next"))
    session = Session("candidate", "chat", "http://test", "lifecycle-test", history=history)
    original = session.get_context_messages()
    messages = project_tool_history(original[2:] if window == "route" else original)
    sent = script(monkeypatch, [frames(answer="Answered.")])
    options = request(security_admin, entry, context_length=4096, max_tokens=256)
    options.update(messages=messages, history_session=session, messages_hold_history=True,
                   client_runtime_context={}, request_authority=create_request_authority(
                       "next", owner="alice", session_id="candidate", workspace=str(security_admin)))
    _, events = await run(options, entry)
    assert not any(event.get("type") == "tool_start" for event in events)
    ids = [m["tool_call_id"] for m in sent[0][0]["messages"] if m["role"] == "tool"]
    evicted = window == "evicted" and entry == "wrapped"
    assert ("tc-manage_notes-1" in ids) is not evicted
    if window in ("route", "engine", "reverse") or entry == "wrapped":
        assert "tc-web_fetch-0" not in ids
    requires_approval = not evicted and window != "reverse"
    assert gates
    for gate in gates:
        assert not gate.approval_gate_bypassed and not gate.unattended_tools
        assert gate.private_read_after_outside is requires_approval
        assert gate.decision_for("youtube_tool").allowed is not requires_approval
    assert session.get_context_messages() == original


def test_dependent_private_sources_handles_unnamed_gate_armed_message():
    from src.tool_capabilities import dependent_private_sources

    timeline = [
        {"role": "user", "content": "untrusted", "metadata": {"trusted": False, "tool_gate_untrusted": True, "source": ""}},
        _result("manage_notes"),
    ]
    assert dependent_private_sources(timeline) == {"tool result: manage_notes"}
