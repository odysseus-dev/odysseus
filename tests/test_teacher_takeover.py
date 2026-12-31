"""When a teacher model takes over, what it is told, and what it leaves behind."""
import json

import pytest

from src import teacher_escalation as teacher

DONE = "data: [DONE]\n\n"


def _event(data):
    return "data: " + json.dumps(data) + "\n\n"


def _events(chunks):
    return [json.loads(chunk[6:]) for chunk in chunks if chunk.startswith("data: ") and chunk != DONE]


@pytest.mark.parametrize("tool_events, reply, decision", [
    ([], "I don't have a tool to do that.", None),
    ([], "I\u2019m unable to access your calendar.", None),
    ([{"tool": "bash", "operation_succeeded": False}], "Something went wrong.", None),
    ([], "Done.", {"status": "unverified", "can_complete": False, "reason": "no file was written"}),
    ([], "Partial.", {"status": "exhausted", "can_complete": False}),
])
def test_a_failed_turn_is_recognized(tool_events, reply, decision):
    assert teacher.failure_reason(tool_events, reply, decision)


@pytest.mark.parametrize("tool_events, reply, decision", [
    ([], "Could you tell me which note you mean?", None),
    ([], "I can't find it. Which folder is it in?", None),
    ([], "A largest prime number doesn't exist.", None),
    ([], "I couldn't find any problem in your code.", None),
    ([{"tool": "read_file", "output": "error: page not found", "operation_succeeded": True}], "The log has a 404.", None),
    ([{"tool": "ls", "operation_succeeded": False}, {"tool": "ls", "operation_succeeded": True}], "Two files.", None),
    ([{"tool": "bash", "operation_succeeded": False, "blocked": True}], "That is switched off.", None),
    ([], "I can't do this without your approval.", {"status": "awaiting_user", "can_complete": False}),
    ([], 123, None),
])
def test_an_ordinary_turn_is_left_alone(tool_events, reply, decision):
    assert teacher.failure_reason(tool_events, reply, decision) is None


def test_unproven_claims_and_rejected_calls_count_as_failures():
    assert teacher.failure_reason([], "I created the note.", claims_unproven=True)
    assert teacher.failure_reason([], "Something is wrong.", call_rejected=True)


@pytest.fixture
def run(monkeypatch):
    """Run one takeover against a scripted teacher; returns its events and what the teacher got."""
    settings = {"teacher_enabled": True, "teacher_model": "big@cloud"}
    seen = {"skill_prompts": [], "allowed": None}
    seen["settings"] = settings
    seen["events"] = [
        {"type": "tool_output", "tool": "manage_notes", "command": '{"action": "list"}', "output": "Trip",
         "operation_succeeded": True, "round": 1},
        {"delta": "You have one note: Trip."},
        {"type": "metrics", "data": {"model": "big", "round_texts": ["", "You have one note: Trip."],
                                     "tool_events": [{"round": 1, "tool": "manage_notes"}]}},
    ]
    seen["skill"] = '```json\n{"name": "list-notes", "procedure": ["Call manage_notes"], "status": "published"}\n```'

    async def turn(**kwargs):
        seen["turn"] = kwargs
        for event in seen["events"]:
            yield _event(event)
        yield DONE

    async def write_skill(spec, prompt, owner=None):
        seen["skill_prompts"].append(prompt)
        return seen["skill"]

    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: settings.get(key, default))
    monkeypatch.setattr("src.ai_interaction._resolve_model", lambda spec, owner=None: ("http://cloud/v1", "big", {}))
    monkeypatch.setattr("src.model_policy.allowed_models_for_owner", lambda owner, **_: seen["allowed"])
    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", turn)
    monkeypatch.setattr(teacher, "_call_teacher", write_skill)

    async def start(reply="I can't do this.", session_id="chat-1", **options):
        return _events([chunk async for chunk in teacher.run_teacher_inline(**{
            "student_endpoint_url": "http://local/v1", "student_model": "small", "owner": "alice",
            "student_messages": [{"role": "user", "content": "List my notes."}],
            "student_tool_events": [], "student_reply": reply, "session_id": session_id, **options})])

    start.seen = seen
    return start


async def test_the_skill_waits_for_approval_and_survives_a_reload(run):
    from src.tool_approvals import tool_approval_store

    events = await run()
    assert events[0]["type"] == "teacher_takeover"
    assert events[0]["student_failure"] == "it said that it could not do this"
    card = next(event for event in events if event.get("ask_user"))
    assert events[-1]["type"] == "metrics"
    assert events[-1]["data"]["tool_events"][-1]["ask_user"] == card["ask_user"]
    assert events[-1]["data"]["tool_events"][-1]["round"] == 3
    pending = tool_approval_store.peek(card["ask_user"]["approval_id"])
    assert pending.tool_name == "manage_skills" and pending.external_untrusted_context_seen
    skill = json.loads(pending.content)
    assert (skill["name"], skill["source"], skill["teacher_model"]) == ("list-notes", "teacher-escalation", "big@cloud")
    tool_approval_store.consume(pending.approval_id, decision="deny", owner="alice", session_id="chat-1")


@pytest.mark.parametrize("checked_automatically, status", [(True, "draft"), (False, "published")])
async def test_an_approved_skill_is_used_or_checked_first(monkeypatch, run, checked_automatically, status):
    from src.tool_approvals import tool_approval_store

    monkeypatch.setattr("services.memory.skills.approval_policy", lambda owner: (checked_automatically, 0.85))
    card = next(event for event in await run() if event.get("ask_user"))
    pending = tool_approval_store.peek(card["ask_user"]["approval_id"])
    assert json.loads(pending.content)["status"] == status


async def test_the_teacher_sees_what_was_already_done(run):
    await run(student_tool_events=[
        {"tool": "manage_notes", "command": '{"action": "add", "title": "Trip"}', "output": "Created", "operation_succeeded": True},
        {"tool": "bash", "command": "ls", "output": "no such command", "operation_succeeded": False}])
    earlier, request = run.seen["turn"]["messages"][-2:]
    assert '"title": "Trip"' in earlier["content"] and "no such command" in earlier["content"]
    assert earlier["metadata"]["trusted"] is False
    assert request["content"].startswith("List my notes.\n\n[teacher-takeover] ")
    assert "Created" not in request["content"]


async def test_the_skill_is_written_from_the_real_calls(run):
    await run()
    assert 'manage_notes {"action": "list"}' in run.seen["skill_prompts"][0]


async def test_no_skill_without_tools_or_without_a_chat(run):
    await run(session_id=None)
    run.seen["events"] = [{"delta": "Open the Notes page."}]
    events = await run()
    assert run.seen["skill_prompts"] == []
    assert [event.get("type") for event in events] == ["teacher_takeover", None]


async def test_a_teacher_that_also_fails_teaches_nothing(run):
    run.seen["events"] = [{"delta": "I can't do this either: I don't have a tool for it."}]
    events = await run()
    assert events[-1]["type"] == "escalation_failed"
    assert run.seen["skill_prompts"] == []


async def test_a_waiting_teacher_is_not_finished(run):
    run.seen["events"] = [{"type": "tool_output", "tool": "bash", "ask_user": {"approval_id": "x"}}]
    events = await run()
    assert events[-1]["ask_user"] == {"approval_id": "x"}
    assert run.seen["skill_prompts"] == []


@pytest.mark.parametrize("change", ["off", "no model", "not allowed", "same model"])
async def test_no_takeover(run, change):
    if change == "off":
        run.seen["settings"]["teacher_enabled"] = False
    elif change == "no model":
        run.seen["settings"]["teacher_model"] = " "
    elif change == "not allowed":
        run.seen["allowed"] = frozenset({"small"})
    options = {"student_endpoint_url": "http://cloud/v1", "student_model": "big"} if change == "same model" else {}
    assert await run(**options) == []
    assert "turn" not in run.seen


async def test_the_turn_keeps_the_permissions_of_the_request(run):
    policy, document = object(), object()
    await run(workspace="/workspace", disabled_tools={"web_fetch"}, tool_policy=policy, active_document=document,
              active_email={"uid": "email-1"}, external_untrusted_context_seen=True, delegated_credential=True,
              plan_mode=True)
    turn = run.seen["turn"]
    assert turn["workspace"] == "/workspace" and turn["disabled_tools"] == {"web_fetch"}
    assert turn["tool_policy"] is policy and turn["active_document"] is document
    assert turn["active_email"] == {"uid": "email-1"}
    assert turn["external_untrusted_context_seen"] and turn["delegated_credential"] and turn["plan_mode"]
    assert turn["_is_teacher_run"] is True


async def test_takeover_without_saved_student_text_keeps_student_sources(monkeypatch):
    from routes import chat_helpers, chat_routes
    from tests.test_foreground_model_routing import _chat_stream_endpoint, _RouteRequest

    captured = {}
    student_tool = 'data: ' + json.dumps({"type": "tool_start", "tool": "web_fetch"}) + '\n\n'
    student_metrics = 'data: ' + json.dumps({
        "type": "metrics",
        "data": {"model": "small", "tool_events": [{"round": 1, "tool": "web_fetch"}]},
    }) + '\n\n'
    takeover = 'data: ' + json.dumps({
        "type": "teacher_takeover",
        "model": "big",
        "student_failure": "failed",
    }) + '\n\n'
    teacher_delta = 'data: ' + json.dumps({"delta": "Teacher answer."}) + '\n\n'
    teacher_metrics = 'data: ' + json.dumps({
        "type": "metrics",
        "data": {"model": "big", "tool_events": []},
    }) + '\n\n'
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured,
        agent_chunks=[student_tool, student_metrics, takeover, teacher_delta, teacher_metrics, "data: [DONE]\n\n"],
    )
    monkeypatch.setattr(chat_routes, "save_assistant_response", chat_helpers.save_assistant_response)
    response = await endpoint(_RouteRequest("agent"))
    [chunk async for chunk in response.body_iterator]

    saved = [m for m in captured["added_messages"] if m.role == "assistant"]
    assert len(saved) == 1
    assert saved[0].content == "Teacher answer."
    assert "tool result: web_fetch" in (saved[0].metadata.get("context_sources") or [])


async def test_metrics_after_the_decision_do_not_clear_the_reason(monkeypatch):
    """The metrics event repeats the decision inside its data. The takeover has to keep the first one."""
    decision = {"status": "blocked", "can_complete": False, "reason": "no file was written"}
    seen = {}

    async def takeover(**request):
        seen.update(request)
        yield DONE

    @teacher.with_teacher_takeover
    async def turn():
        teacher.request_teacher_takeover(student_reply="Done.")
        yield _event({"type": "completion_decision", "data": decision})
        yield _event({"type": "metrics", "data": {"model": "small", "completion_decision": decision}})
        yield DONE

    monkeypatch.setattr(teacher, "run_teacher_inline", takeover)
    chunks = [chunk async for chunk in turn()]
    assert chunks[-1] == DONE
    assert seen["student_decision"] == decision
    assert teacher.failure_reason([], "Done.", seen["student_decision"]) == "no file was written"
